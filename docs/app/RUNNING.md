# Running the app

The shot-logging app in `app/`: how to run it locally, how sign-in works, and how it's deployed on Cloud Run. The plan and
design are in `PLAN.md` and `DESIGN.md` (branch `app-plan`).

## Locally

```bash
make app                     # http://127.0.0.1:8000 over ./lake, signed in as the owner, no password
HOST=0.0.0.0 make app        # reachable from a phone on the same network
```

`make app` sets `COFFEEDATA_LOCAL_OWNER=1`, which, without `SESSION_SECRET`, uses a stub that treats every request
as the owner (`COFFEEDATA_OWNER_ID`, default `owner`). Anyone who can reach it can log shots, so keep it on your own
network. The stub runs only when asked for by that variable, and refuses to start on Cloud Run (or a Hugging Face
Space). Started any other way without `SESSION_SECRET` and `AUTH_PEPPER`, the app serves nothing but a "not set up"
notice.

To try real sign-in locally, with accounts in `./lake-users`:

```bash
SESSION_SECRET=$(openssl rand -hex 32) AUTH_PEPPER=$(openssl rand -hex 16) OWNER_SETUP_CODE=pick-one \
  COFFEEDATA_INSECURE_COOKIES=1 make app
```

`COFFEEDATA_INSECURE_COOKIES=1` drops the cookie's `Secure` flag, which plain http on a LAN address needs. Chrome
accepts Secure cookies on `localhost` without it. On Cloud Run (or a Space) the app refuses to start while it is set.

Every screen and API call needs a signed-in session except the few listed in `PUBLIC` (`app/auth.py`): health,
sign-in, join, reset, the offline page and the static files. A new route is private until it is added there, and
`tests/test_auth_gate.py` checks every registered route. Pages and photos for a signed-in person are sent with
`Cache-Control: no-store, private` and `Vary: Cookie`, so no browser HTTP cache or shared cache keeps them. The
app's own service worker is the exception: it keeps the last copy of the screens used at the machine (Today, Log
shot, New bag, Coffees, a coffee, History, Settings), and up to 60 bag photos, so they open offline. It clears them
on sign-out and whenever the sign-in screen opens (except after "couldn't check your sign-in", when the session may
still be good). The password forms post: if app.js didn't wire one, the page comes back with a notice and the
username as typed, and nothing is done with what was sent.

## Sign-in

- **Accounts** live in their own private dataset, `COFFEEDATA_USERS` (`users/` and `invites/`, one Parquet file
  per change, latest wins). dbt, the MCP server and the weekly run never read it.
- **Passwords** are HMAC-ed with `AUTH_PEPPER`, then hashed with Argon2id (64 MiB, 3 passes, 4 lanes). They need
  at least 10 characters, and common passwords and the username are refused.
- **The owner** is the first account. Creating it needs `OWNER_SETUP_CODE`. Each value of the code works once: it
  creates the owner, or later, typed on the reset screen, resets the owner's password. To use it again, put a new value
  in the secret. The owner keeps the id that shots from before accounts belong to.
- **Sessions** are a signed cookie (`SESSION_SECRET`): HttpOnly, Secure, SameSite=Lax, 90 days, renewed after a
  day of use. Sign out and a password change sign out every other phone too: a session is a stateless token, so
  sign-out ends it by bumping the account's `session_epoch` rather than only clearing this phone's cookie.
- **Lockouts:** five failed sign-ins for a username from one address, or twenty from one address, lock that for 15
  minutes. Across addresses a username is never locked, only slowed: after ten failures each try waits up to 30 s.
  Usernames aren't shown to anyone signed out.
- **Invites and reset codes:** the owner makes a one-time invite link (valid a week) or a reset code under Setup →
  Invite someone. Codes are 80-bit, shown once, and only their SHA-256 is stored.

Every read and write is scoped to the user in the cookie, never to a `user_id` in the request.

## On Cloud Run

The app runs on Google Cloud Run in `us-central1` at `app.registry.coffee`. Terraform describes all of
it, in `src/terraform/` (the original GCP setup's place and style):

- an Artifact Registry repository for the image (`app/Dockerfile`, which is a plain container for any host);
- the Cloud Run service: scales to zero, at most **one** instance, 1 GiB, CPU only during requests, startup CPU
  boost, up to 250 requests at once, a 120 s request timeout, and a startup probe that allows about two minutes.
  One instance because shots, accounts, the write lock and the sign-in limits live in memory;
- Secret Manager secrets for the five app secrets (seven once email is on, below), mounted as environment variables,
  readable only by the service's own runtime account;
- Workload Identity Federation, so GitHub Actions on `main` can deploy without a JSON key;
- the domain mapping for `app.registry.coffee`;
- a $20 monthly budget alert, an alert on any ERROR log line or 5xx, and an uptime check on `/health` every
  15 minutes, all emailed to the owner.

`.github/workflows/deploy.yml` builds the image and checks the Terraform on every pull request. On `main` it waits
for `ci` to pass on the push, then pushes the image and deploys it by digest, once the variables below are set. It
deploys only main's newest commit, so an older commit whose `ci` finished late never replaces a newer one, and it
deploys after docs-only merges too (the same app, restarted). Running the workflow by hand from `main` deploys main's
newest commit if `ci` passed on it; with `force` checked, even if it didn't. With the variable `GCP_ADMIN_SERVICE`
set, the same image then goes to the admin service, through the `admin` environment, where a required reviewer can
be added in the repository's settings, as long as the app still runs that image (a later run's deploy carries on
from there), so the app and the admin never stay on different images. A deploy while traffic is pinned (Rolling
back, below) ends with a warning on the run, and leaves the admin where it is.

**The admin's first apply** takes two applies, like the app's secrets (Owner's steps, 5): its service reads three
secrets at version `latest`, and Cloud Run refuses a service whose secret has no version. `admin_enabled` in
`src/terraform/ci.tfvars` (off by default) holds back the service, its public invoker, its domain mapping and its
alerts. In order (the commands are in docs/admin/README.md, "The first apply, in order"):

1. the first apply, with `admin_enabled = false`: the account, the three empty secrets and their grants, the state
   bucket, and the control plane (the Cloud SQL instance, its database and IAM user, the snapshot bucket, the job
   grants);
2. you add the three secret values (`ADMIN_SESSION_SECRET`, `ADMIN_ENROLL_TOKEN`, `ADMIN_HF_TOKEN`);
3. a small PR sets `admin_enabled = true` in `ci.tfvars`;
4. its apply makes the service (on Google's sample image), the invoker, the domain mapping and the alerts;
5. by hand, the deploy account's two grants: Cloud Run Developer on the admin service only, and Service Account User
   on `registry-coffee-admin-run` only;
6. set `GCP_ADMIN_SERVICE`; the next deploy puts the app's image on the admin.

Once the deploy job has pushed the app's image, the same run does two more things, neither of which deploys
anything, and both whether or not the rollout then succeeded:
- `attest` signs build provenance for the app's image (which workflow run and commit made that digest);
- `ingest-image` builds the ingestion jobs' image from the same commit, checks it starts, pushes it beside the
  app's (`.../ingest:<commit>`) and signs its provenance. The jobs run it only once Terraform pins its digest
  (`docs/ingestion/RUNBOOK.md` §1 and §4). The start check is small: the CLI's help, the packages the jobs
  import, DuckDB's httpfs. It doesn't prove a crawl or a build works.

Check an image's provenance (it needs `gh` signed in, and read access to the registry, which is private:
`gcloud auth configure-docker us-central1-docker.pkg.dev`):

```bash
gh attestation verify oci://<image>@sha256:<digest> --repo jtouley/coffee-data-tracker \
  --signer-workflow jtouley/coffee-data-tracker/.github/workflows/attest.yml --source-ref refs/heads/main \
  --format json | jq -e 'length > 0 and all(.[]; .verificationResult.signature.certificate.buildConfigURI ==
    "https://github.com/jtouley/coffee-data-tracker/.github/workflows/deploy.yml@refs/heads/main")'
```

It proves the digest was signed by `attest.yml` on main (`--signer-workflow`, `--source-ref`), in a run of
`deploy.yml` on main (the certificate's build config, which `gh` has no flag for, hence the `jq`), from which commit.
`--repo` is load-bearing: `attest.yml` is public, so another repository could call it, and `--repo` refuses its
attestations. Only `deploy.yml` calls `attest.yml` here (`tests/test_deploy_identity.py`). It doesn't prove ci passed
on that commit: a manual deploy with `force` builds and signs too.
An app image signed before `attest.yml` existed names `deploy.yml` as its signer (and build config): check it with
`--signer-workflow jtouley/coffee-data-tracker/.github/workflows/deploy.yml --source-ref refs/heads/main` and no `jq`.
The ingest image is signed by `deploy.yml`'s `ingest-image` job, a job written in `deploy.yml`, so signer and build
config are the same file and its check (RUNBOOK §1, `verified-ingest-image.sh`) pins both with `--signer-workflow`.

**A red run after a deploy.** If `deploy` (and `deploy-admin`) are green and only `attest` or `ingest-image` is
red, production was updated and is fine; what is missing is a signature or the ingest image.
- Use **Re-run failed jobs**. `attest` signs the same digest again. `ingest-image` builds, pushes and signs again;
  the commit's tag then points at the new, signed image.
- Don't use **Re-run all jobs** for this: it runs the deploy again. That is harmless when main has moved on (the
  run skips), and otherwise builds and deploys a new image of the same commit.
- An app image whose deploy step failed is still signed, so a revision deployed from it by hand later verifies,
  and the ingest image for that commit is still built.
  An ingest image whose signing failed stays in the registry unsigned; RUNBOOK §1's script refuses it until the
  job is re-run.

**A failed smoke test.** Each deploy gives its new revision no traffic until it answers
(`src/coffeedata/live_smoke.py`). The revision is deployed with `--no-traffic` and the tag `deploy-<run id>-<attempt>`,
and that tag's run.app URL is checked signed out: on the app `/health`, the sign-in and join pages, the sign-in
redirect from `/`, from an unknown path and the 401 from the API, and the stylesheet; on the admin its sign-in page.
Only then does the revision get the traffic, and then the live domain is checked the same way; anything that fails
after the move (the check, or an error) moves the traffic back. The job summary has one line for the outcome: passed,
deploy failed or smoke test failed (production unchanged), or rolled back.
- A red `deploy` or `deploy-admin` with one of those lines means production is still on the revision named in the
  summary. Nothing to undo: fix `main`, and the fix's deploy goes live once it passes.
- Before each deploy, the serving revision is tagged `held`, and a passing deploy removes the tag. While a failed or
  stopped run leaves it on the revision that has the traffic, the next deploy knows the pin is the workflow's own and
  lifts it.
- A revision that failed (or that serves no one because traffic is pinned) loses its `deploy-…` tag, so it has no
  public URL. To debug one, tag it by hand (`update-traffic … --update-tags debug=<revision>`) and remove the tag
  when done: every revision runs with production's secrets and is public to anyone with the URL.
- If only the admin's smoke test fails, the app has the new image and the admin keeps the old one until a later
  deploy passes for both (see "App and admin together" for shared-code changes).
- To check a URL by hand: `PYTHONPATH=src python3 -m coffeedata.live_smoke check app <url>` (or `admin`).

**Which jobs can act as the deploy account.** The Workload Identity provider (`src/terraform/deploy.tf`) accepts a
token only when all of these hold, the same claims the bootstrap's plan and apply providers pin:
- `repository_id`, `repository_owner_id` and `repository` are this repository's (the ids can't be re-registered by
  someone else, a name can), and the runner is GitHub-hosted;
- `ref` is `refs/heads/main` and the event is `workflow_run` or `workflow_dispatch`, the two `deploy.yml` deploys on;
- both `workflow_ref` and `job_workflow_ref` are `.github/workflows/deploy.yml@refs/heads/main`.

The deploy account's grant names the repository by id (`attribute.repository_id`), not by name.

GitHub's token names the workflow file a job is written in, never the job: every job written in `deploy.yml` has the
same claims, so the condition can't tell them apart. Inside `deploy.yml` the line is `id-token: write`: only
`deploy`, `deploy-admin` and `ingest-image` hold it, the three that push or deploy. `attest` needs a token for its
signing certificate, so its steps live in `attest.yml`, a reusable workflow `deploy.yml` calls in the same run; its
token's `job_workflow_ref` is `attest.yml`, which the condition refuses once the provider change below is applied
(until then the old condition, which reads only `workflow_ref`, still accepts it). `tests/test_deploy_identity.py`
pins the condition's terms and checks that no other job holds `id-token: write` or Google sign-in. A GitHub
environment per deploying job would also separate them, but needs repository settings and an apply in the same
moment as the merge.

`ingest-image` signs its own image as its last step, so GitHub's signing action runs in a job already signed in as
the deploy account; moving that signature to `attest.yml` too would change RUNBOOK §1's signer check (#193).

**Changing this provider or its grant.** These changes never go through GitHub: the guard refuses them, and the
owner applies them from Cloud Shell with `scripts/tf_break_glass.sh` and a typed `override` (Break-glass, below).
- **First, nothing else pending.** Before merging, main's own Terraform must be applied (no `terraform-apply` run
  waiting). After the merge every GitHub apply stops at the guard, and a waiting run refuses once a newer Terraform
  commit is on main, so a change still pending would end up in the break-glass plan.
- **Merge, then apply.** The script plans only main's tip. Between the two, deploys keep working (the workflow side
  works under the old and the new condition), and `terraform-apply.yml` runs on main stop at the guard: apply
  promptly, at a moment no `deploy` run is in progress.
- **The plan.** For the change that added the ids and `job_workflow_ref` (#191), exactly 1 to add, 1 to change, 1 to
  destroy:
  - `google_iam_workload_identity_pool_provider.github` updated in place (the condition, and
    `attribute.repository_id` added to the mapping; neither forces a replace);
  - `google_service_account_iam_member.deploy_from_github` replaced, the new grant created before the old one is
    removed.

  The guard prints three `FAIL` lines, all expected: `no-delete-or-replace` (the grant's replace),
  `workload-identity` (the provider and the grant) and `guarded-accounts` (the grant names the deploy account).
  Anything else in the list, or any other guard failing, such as a `usage_dropped` alert policy main hadn't applied
  yet: stop, type nothing. Then revert the `deploy.tf` part on main, let GitHub's apply (with its approval) land the
  pending change, and merge the provider change again.
- **The override**: `override M-1: deploy WIF condition and grant by repository id (#191)`. It is logged to
  `~/break-glass.log`.
- **After the apply.** The provider's mapping and the IAM grant are eventually consistent: a deploy in the next few
  minutes can fail to sign in with a 403. Re-run failed jobs. Then run `deploy` by hand from main once to check.

### Owner's steps

Nothing here was created for you. Once, in this order:

1. **Project:** the app uses the original `coffee-data-tracker` project. `gcloud projects describe
   coffee-data-tracker`: reuse it if it exists, or create it with that ID (`gcloud projects create
   coffee-data-tracker`). Link a billing account; the free tier still needs one. Then `gcloud auth
   application-default login`. If the old Cloud Function from archive/v0-gcp is still deployed, its `allUsers`
   invoker can be removed by hand (`gcloud functions remove-iam-policy-binding`), or the function deleted.
2. **State bucket:** `gcloud storage buckets create gs://coffee-data-tracker-tfstate --location=us-central1`.
3. **Domain prerequisites** (both before the domain mapping; DNS steps are in `runbook/domain-and-dns.md` from #19):
   - verify `registry.coffee` as a Domain property in Google Search Console, with the account that runs
     Terraform as a verified owner;
   - add a CAA record `0 issue "pki.goog"` next to the existing Let's Encrypt one, or Google's managed certificate
     can't be issued.
4. **Apply, in two parts.** The service reads every secret at version `latest`, so the secrets need values
   before the service can be created. First the APIs and the empty secrets:

   ```bash
   cd src/terraform
   cp terraform.tfvars.example terraform.tfvars   # billing_account, owner_email
   terraform init -backend-config="bucket=coffee-data-tracker-tfstate"
   terraform apply -var-file=ci.tfvars -target=google_project_service.apis -target=google_secret_manager_secret.app
   ```

5. **Secret values**, one version for each of the five (Terraform only creates the empty secrets; values never go
   through it or its state). Don't put a value on the command line, where it stays in the shell history. Either
   paste it, then press Ctrl-D twice (no Enter, which would add a newline):

   ```bash
   gcloud secrets versions add HF_TOKEN --data-file=-
   gcloud secrets versions add ANTHROPIC_API_KEY --data-file=-   # without a real key, New bag falls back to typing
   ```

   or generate it in place:

   ```bash
   openssl rand -hex 16 | tr -d '\n' | gcloud secrets versions add AUTH_PEPPER --data-file=-
   openssl rand -hex 32 | tr -d '\n' | gcloud secrets versions add SESSION_SECRET --data-file=-
   openssl rand -hex 8 | tr -d '\n' | tee /dev/tty | gcloud secrets versions add OWNER_SETUP_CODE --data-file=-   # note it for step 8
   ```

   (The app strips surrounding whitespace from every secret anyway, so a stray newline does no harm.) Then
   everything else: `terraform apply -var-file=ci.tfvars`.
6. **GitHub variables** (Settings → Secrets and variables → Actions → Variables), from `terraform output`:
   `GCP_WIF_PROVIDER`, `GCP_DEPLOY_SA` and `GCP_IMAGE`. Then run the deploy workflow once, or push to main.
7. **DNS:** add `CNAME app -> ghs.googlehosted.com.` at Namecheap (`runbook/check-dns.sh` checks it). The
   certificate follows within about an hour.
8. Open `https://app.registry.coffee`, create the owner's account with the setup code, then add your grinder and
   basket in Setup.

### Secrets

| Secret | What it is |
|---|---|
| `HF_TOKEN` | Writes the lake, the users dataset and the photo dataset |
| `ANTHROPIC_API_KEY` | Reads bag labels (10 reads per person per day). It needs a value for the service to start; with a placeholder instead of a real key, New bag asks you to type the coffee |
| `AUTH_PEPPER` | 16+ random characters mixed into every password hash. Changing it breaks every password |
| `SESSION_SECRET` | 32+ random characters that sign the cookie. Changing it signs everyone out |
| `OWNER_SETUP_CODE` | Creates the owner's account, or resets the owner's password on the reset screen. Each value works once; set a new one to use it again. It needs a value for the service to start, even once the owner exists |
| `EMAIL_KEY` | Email only (`email = true`). 32 random bytes, base64 (`openssl rand -base64 32`). Seals members' email addresses and keys their lookup hash. Losing it makes every stored email unreadable; rotate it with `app.rekey` (Email, below), never by just replacing it. Missing or malformed: the email features are hidden and the app still starts |
| `RESEND_API_KEY` | Email only. A Resend API key with "Sending access" to the sending domain only. Without it, on Cloud Run, the email features are hidden |

`python -c "import secrets; print(secrets.token_urlsafe(32))"` makes a good random string. Until `AUTH_PEPPER`,
`SESSION_SECRET` and `HF_TOKEN` are set, every page returns 503 and names the missing secrets, never their values.

Sign-in limits key on the phone's address: the `X-Forwarded-For` entry Cloud Run's front end appends
(`COFFEEDATA_PROXY_HOPS=1`, set in the Dockerfile), never what the client sent. Uvicorn runs without
`--proxy-headers`.

The dataset locations are set in the Dockerfile:

- `COFFEEDATA_LAKE`: `hf://datasets/jtouley/coffee-data`
- `COFFEEDATA_USERS`: `hf://datasets/jtouley/coffee-data-users`
- `COFFEEDATA_PHOTOS`: `hf://datasets/jtouley/coffee-data-photos`

### Starting up

The app loads shots from the weekly `marts/fct_shot.parquet` export, then reads the shot files written from a day
before it: one directory listing instead of one request per shot file. Without an export, or if the listing fails,
it reads every shot file.

### Debugging

Logs are JSON lines with `severity` and a trace id, so each request's lines group together in the Logs Explorer.
Each request writes one access line with the method, the route template (`/shot/{shot_id}`, never the ids),
status, `latency_ms` and `user_id`. Saves log the table, the id and how long publishing took. Headers, bodies,
query strings and tokens are never logged.

```bash
S='resource.type="cloud_run_revision" AND resource.labels.service_name="registry-coffee"'
gcloud logging read "$S" --freshness=1h --limit=50                                   # the last hour
gcloud logging read "$S AND severity>=ERROR" --freshness=1d                          # errors, with stack traces
gcloud logging read "$S AND jsonPayload.user_id=\"<user_id>\"" --freshness=1d        # one person's requests
gcloud logging read "$S AND trace=\"projects/<project>/traces/<trace_id>\""          # every line of one request
gcloud logging read "$S AND jsonPayload.message=\"saved\"" --freshness=1d            # writes and publish times
```

A request's trace id is on its access line (`logging.googleapis.com/trace`). Errors also appear in Error
Reporting. Locally, `COFFEEDATA_JSON_LOGS=1 make app` prints the same JSON lines.

### Rolling back

Every deploy makes a new revision, and each revision keeps the image digest it was deployed with.

**Before you start.** You need `gcloud` signed in as an account with `roles/run.developer` (or Owner) on the project,
and the project set: `gcloud config set project <project_id>` (the `project_id` in Terraform's variables). With the
repository variables `GCP_SERVICE` or `GCP_REGION` set, use their values instead of `registry-coffee` and
`us-central1` below.

**App and admin together.** They run the same image, so a bad change in shared code (anything outside `admin/`)
is bad in both: roll back both, to revisions with the same image. The admin service (`registry-coffee-admin`, when
`GCP_ADMIN_SERVICE` is set) rolls back the same way, with its own name in place of `registry-coffee`.

**Stored data.** A rollback changes the code, not the data. Before going back past a change to what the app writes
(the users dataset's tables, `USER_TABLES` in `src/coffeedata/lake.py`, or the shot and bag records), check that
the older code can read what the newer one wrote. A new column is ignored by older readers; a changed meaning or
type isn't. Each image is pushed with its commit as its tag, so the revision's commit is:

```bash
image=$(gcloud run revisions describe <previous> --region us-central1 --format='value(spec.containers[0].image)')
gcloud artifacts docker tags list "${image%@*}" --filter="version~${image#*@}" --format='value(tag)'
git log -p <that commit>..main -- src/coffeedata/lake.py app/accounts.py
```

To go back to the last good revision while the fix is made:

```bash
gcloud run revisions list --service registry-coffee --region us-central1    # newest first: pick the last good one
gcloud run services update-traffic registry-coffee --region us-central1 --to-revisions=<previous>=100 --remove-tags held
```

`--remove-tags held` makes the pin yours. Without it, a `held` tag a deploy left on that same revision (see "A failed
smoke test") would let the next passing deploy move the traffic back to the newest revision.

**Check it worked.** `curl -fsS https://app.registry.coffee/health` answers 200, `gcloud run services describe
registry-coffee --region us-central1` shows 100% on `<previous>`, and the "registry.coffee: errors" alert stops
firing (Monitoring, Alerting; it closes on its own once the errors stop).

> **Pinned traffic stays pinned.** Once traffic is sent to a named revision, every later deploy makes a new revision
> that gets **0%** of the traffic. The deploy job still succeeds, with a warning that traffic is pinned ("all
> subsequent deployments use that traffic split pattern going forward", in Cloud Run's
> [rollouts and rollbacks](https://cloud.google.com/run/docs/rollouts-rollbacks-traffic-migration)). So the fix's own
> deploy changes nothing until traffic is moved back.

Once the fix is on `main` and its deploy has finished, send traffic back to the newest revision, and check it the
same way:

```bash
gcloud run services update-traffic registry-coffee --region us-central1 --to-latest
gcloud run services describe registry-coffee --region us-central1    # 100% to the latest revision
curl -fsS https://app.registry.coffee/health
```

### Changing the infrastructure (Terraform)

Since the last Cloud Shell run (`docs/ingestion/final-shell-run.sh`), a change to `src/terraform/` goes through
GitHub, and applies only after the owner's second account, `jtouleyrou`, approves it:

1. **Open a PR.** `terraform-plan.yml` plans it and comments the guard's verdicts and the list of changes (actions
   and addresses, never values). The PR plan is advisory.
2. **Merge.** `terraform-apply.yml` plans main again as the read-only account, with `src/terraform/ci.tfvars` and
   the `TF_VAR_*` repository secrets and variables. It runs the guard (`scripts/tf_plan_guard.py`), saves the plan
   to the private bucket `coffee-data-tracker-tf-plans`, and writes the change list, with IAM changes first, and the
   plan's SHA-256 to the run's summary. Then it waits on the `terraform-apply` environment. No changes: the run
   ends there. Start it as the main account, never as `jtouleyrou`.
3. **Approve, signed in as `jtouleyrou`.** Open the run (Actions, terraform-apply) and read its summary: the IAM
   changes, then each resource with the attributes that change (names, never values). Read the commit's diff of
   `src/terraform/` too, and of `.github/workflows/terraform-*.yml` and `scripts/tf_plan_guard.py` if it touches
   them: the approval page shows neither. Then Review deployments, Approve. A run you won't approve: Reject it, so the
   pending run behind it can go ahead. GitHub keeps only the newest pending run (a newer push replaces an older one)
   and ends an unanswered one after 30 days.
4. **The apply job** refuses, changing nothing, unless:
   - this is the run's first attempt and `jtouleyrou` approved it;
   - the environment's settings read back exactly as set: that reviewer alone, self-review prevented, `main` only,
     no administrator bypass;
   - the plan is under a day old, no newer Terraform commit is on main, and the downloaded plan has the SHA-256 shown
     before the approval;
   - the state hasn't changed since the plan, the guard passes again, and a fresh plan shows the same changes (no
     drift);
   - it isn't Monday or Tuesday (UTC), Sunday from 23:00, or 02:00-05:00 on the 1st, and no ingestion job runs.

   It then applies that saved plan, never a fresh one, checks that every job runs the pinned image, and deletes the
   plan. After a refusal, run the workflow again from `main` once its cause is gone (a re-run of the same run never
   applies); the new plan waits for a new approval.

**If an apply fails partway**, Terraform keeps what it finished in the state and nothing else runs. Terraform's own
messages are never shown: they can quote private values, and the `TF_VAR_*` repository variables aren't masked. The
log and the run's summary show a fixed message, the affected addresses and, under "Why", what an allow-list can say
about each error (`scripts/tf_error_reasons.py`):

```
::error::terraform apply failed (1 error). Terraform's own messages are not shown here: ...
  resource google_monitoring_alert_policy.usage_dropped[0]
  at usage.tf:163
Why (permission names and a fixed list of reasons only; anything else in Terraform's message is not shown):
  error 1, google_monitoring_alert_policy.usage_dropped[0]: 403 permission denied: logging.notificationRules.create
  if the bootstrap on main grants this, run the by-hand bootstrap block (docs/app/RUNNING.md) and run this workflow again from main
```

- **The reason** is one of `403 permission denied`, `404 not found`, `409 already exists`, `400 invalid argument`,
  `quota`, `API not enabled` and `5xx server error`, chosen by the HTTP status or status word in Terraform's message
  (409 and 400 by the status alone, so a 409 from a concurrent change reads `already exists` too). An error that
  matches none of them has no line.
- **The permission** is shown only where the message says which permission was denied, only if it has a
  permission's shape (letters and dots, three or four parts), and only if it starts with a service this project uses
  (`SERVICES` in the script: add a service there when a new one is first denied). `403 permission denied` with no
  name means no permission was recognised in Terraform's message: find the denied call in Cloud Audit Logs,
  principal `registry-coffee-tf-apply@…`.
- **What to do with a denied permission:** look for it in `src/terraform/bootstrap/iam.tf` on main. If a role of the
  apply account already holds it, the bootstrap hasn't been applied since: run the by-hand bootstrap block (the
  `cd src/terraform/bootstrap && terraform init ...` block below, reading its plan before the yes), then run
  `terraform-apply` again from main. If no role holds it, add it in a PR first (and to
  `tests/test_bootstrap_roles.py`), then the same two steps.

For anything else, plan in Cloud Shell. Fix the cause in a PR, or run
the workflow again; the new plan shows what is left. A lock left by a dead runner is cleared from Cloud Shell:
`terraform force-unlock <lock id>`, once you're sure no apply is running. If the first plan fails on the budget
(`google_billing_budget.monthly`), the plan account's project-scoped budget role isn't enough: give it
`roles/billing.viewer` on the billing account instead (`src/terraform/bootstrap/iam.tf`).

**What an approved apply can do.** The apply account manages what the main root manages, so once you approve, it can set
IAM on the secrets (and so reach their values), on the image repository, the Cloud Run service and jobs and the staging
bucket (and so raw ingestion data), read the image repository's images, which Cloud Run checks as whoever deploys a job
or service (its role holds no push or delete permission itself, though the repository's settings and IAM it can change
reach both), run any image as the runtime, ingest or scheduler account, and create log-based alert policies and
notification channels of any type. That last one means an approved apply could copy fields of matching log entries
(through a policy's `label_extractors` or its documentation) into a notification on a channel it creates, such as a
webhook to an outside address: a narrow path for log content, not a sink, and the guard checks neither channel types nor
extractors. That is what the approval is for: read the IAM section of the summary first, and for any new or changed
notification channel its type and address, and any `label_extractors` on an alert. It cannot write a workload identity
pool or provider, a custom role, the project's IAM, or IAM on any service account. The guard refuses:
- any change to the deploy, plan, apply or agent account, anything else that names the plan, apply or agent account,
  a key for any account, or a custom role;
- a grant on any resource that names the plan, apply or agent account; one that names the deploy account, except exactly
  its registry writer and service developer roles (`deploy.tf`), which a PR may change;
- a grant, on any resource, of a custom role or a role that impersonates accounts, makes keys or administers roles;
- in project or service-account IAM, a role, account or policy unknown at plan, or a member unknown at plan unless
  the same plan creates the (non-guarded) account it will be;
- any change to a workload identity pool or provider, or a grant on them;
- on the ingest network or router, any type but subnets, NATs and the jobs (and Shopify's path, as before);
- any delete or replace; a job image other than the pinned one; a service image Terraform sets that isn't the app's,
  pinned by digest.

Other grants, such as a secret's reader or the staging bucket's users (to an account created in the same plan too),
are listed in the IAM section, not refused.

**Not through GitHub, on purpose:** what the guard refuses, the bootstrap root `src/terraform/bootstrap/` (the plan
and apply identities and the plans bucket: the gate is not managed by what it gates), secret values, DNS. These, and
the break-glass below, are the owner's, from Cloud Shell.

**Residual risk.**
- Google issues the apply token to any job that runs in the `terraform-apply` environment. It can't see who approved.
- An account with admin rights on this repository, including any tool that holds such a credential, could loosen
  the environment's reviewers.
- The workflow's checks are code on `main`. An admin can merge a change to them, and `main` has no ruleset today,
  so that path is open: a ruleset on `main` (pull request with `jtouleyrou`'s review on these files, no bypass) closes
  it. The owner hasn't created it yet.
- What stands in the way:
  - the environment's own required reviewer;
  - the workflow's checks, which fail closed: it applies only when it can verify a `jtouleyrou` approval of this
    run's first attempt, bound to the plan's hash;
  - for this project's agent sessions, a proxy that refuses environment and ruleset changes.
- The proper fix: agents stop using an admin credential. Give them their own account or app with write access and
  no administration, and require `jtouleyrou`'s review of `.github/workflows/terraform-*.yml`,
  `scripts/tf_plan_guard.py` and `src/terraform/**`.

**Break-glass** (GitHub down, or the pipeline broken): in Cloud Shell, with a clean checkout of `main` and your
`terraform.tfvars`, run `bash scripts/tf_break_glass.sh`. It loads main's `ci.tfvars` after your `terraform.tfvars`,
as GitHub does, so it plans the same settings. It plans into a private temporary folder, runs the guard, lists the
changes and applies that saved plan only after a yes. If the guard refuses, it applies only after you type
`override <reason>`, which it appends, with the time, the commit and the refusing guards, to `~/break-glass.log`.
It refuses a checkout that isn't main's tip, or that holds a file Terraform would load beyond main's (an ignored
`*_override.tf` or `*.auto.tfvars`, say). The state lock is shared, so this is safe beside a waiting run.

If the script itself is broken, by hand (each step only if the one before succeeded; read the list before the yes):

```bash
cd src/terraform && d=$(mktemp -d) && terraform init -backend-config="bucket=coffee-data-tracker-tfstate" >/dev/null &&
  terraform plan -var-file=ci.tfvars -out="$d/bg.plan" >"$d/plan.log" 2>&1 && terraform show -json "$d/bg.plan" >"$d/bg.json" &&
  python3 -I ../../scripts/tf_plan_guard.py check "$d/bg.json" && python3 -I ../../scripts/tf_plan_guard.py render "$d/bg.json" &&
  read -r -p "apply exactly this plan? [y/N] " a && [ "$a" = y ] && terraform apply "$d/bg.plan"; rm -rf "$d"
```

**Agent access.** The Claude agent sessions have their own account, `registry-coffee-agent@…`
(`src/terraform/bootstrap`, the bootstrap's `agent_service_account` output). It reads logs (not Data Access audit logs),
Cloud Run's service and jobs with their executions and IAM, Cloud Build's builds, Scheduler's jobs, and the
`registry-coffee` image repository, and it changes nothing. Not `roles/viewer`: on a bucket with uniform access, a
project Viewer may read objects (Cloud Storage's convenience values), so it would reach the state, the saved plans and
the staging bucket. The plan guard refuses any change that names it. It has no standing way to act as another account: a
production change needs your direct instruction in the session and a grant that expires, which only you make. From Cloud
Shell, as the owner:

```bash
P=coffee-data-tracker
AGENT=registry-coffee-agent@$P.iam.gserviceaccount.com
APPLY=registry-coffee-tf-apply@$P.iam.gserviceaccount.com
```

- **A key that expires in 7 days.** The private key is made here and never given to Google: Google holds only the
  certificate, whose end date is the key's. It leaves Cloud Shell only inside the key file you paste into the cloud
  environment's `GOOGLE_CREDENTIALS` variable (claude.ai, the environment's settings; its variables are stored in plain
  text, so use a personal environment). Then the local copies are shredded:

  ```bash
  d=$(mktemp -d) && cd "$d" && umask 077 &&
    openssl req -x509 -nodes -newkey rsa:2048 -days 7 -subj "/CN=$AGENT" -keyout key.pem -out cert.pem &&
    id=$(gcloud iam service-accounts keys upload cert.pem --iam-account="$AGENT" --project="$P" --format='value(name.basename())') &&
    uid=$(gcloud iam service-accounts describe "$AGENT" --project="$P" --format='value(uniqueId)') &&
    python3 -I -c 'import json, sys; e, k, u, p = sys.argv[1:]; print(json.dumps({"type": "service_account",
      "project_id": p, "private_key_id": k, "private_key": open("key.pem").read(), "client_email": e,
      "client_id": u, "token_uri": "https://oauth2.googleapis.com/token"}))' "$AGENT" "$id" "$uid" "$P" >key.json &&
    gcloud iam service-accounts keys list --iam-account="$AGENT" --project="$P" --managed-by=user &&
    base64 -w0 key.json && echo
  ```

  Copy that last line into `GOOGLE_CREDENTIALS`, then:

  ```bash
  clear; cd ~ && shred -u "$d"/key.pem "$d"/key.json "$d"/cert.pem && rmdir "$d" && umask 022
  ```

  The list shows the new key and its expiry (`EXPIRES_AT`, 7 days on). In the session, the agent decodes it to a file
  of its own and signs in with it:
  `k=$(mktemp) && printf %s "$GOOGLE_CREDENTIALS" | base64 -d >"$k" && gcloud auth activate-service-account --key-file="$k"`.
  An organization policy that refuses key uploads (`iam.disableServiceAccountKeyUpload`) stops the upload with a 400:
  nothing is made.
- **A break-glass grant, for one change.** Let the agent act as the apply account until a time you set, in UTC (two
  hours here):

  ```bash
  until=$(date -u -d '+2 hours' +%Y-%m-%dT%H:%M:%SZ) &&
    gcloud iam service-accounts add-iam-policy-binding "$APPLY" --project="$P" \
      --member="serviceAccount:$AGENT" --role=roles/iam.serviceAccountTokenCreator \
      --condition="expression=request.time < timestamp(\"$until\"),title=agent-break-glass-${until%%T*}"
  ```

  It stops working at that time by itself. Remove it when the change is done (an expired binding stays in the policy
  until removed):
  `gcloud iam service-accounts remove-iam-policy-binding "$APPLY" --project="$P" --member="serviceAccount:$AGENT" --role=roles/iam.serviceAccountTokenCreator --all`.
- **How the agent runs it.** `scripts/tf_break_glass.sh` signs in with whatever credentials it is given; Terraform's
  Google provider and its `gcs` state backend both act as the apply account when `GOOGLE_IMPERSONATE_SERVICE_ACCOUNT`
  is set. The agent runs it from a clean checkout of main's tip, with Terraform 1.9.8, with `GOOGLE_CREDENTIALS` unset
  (both read that variable as the key's JSON itself, not base64) and `GOOGLE_APPLICATION_CREDENTIALS` set to its
  decoded key file:
  `env -u GOOGLE_CREDENTIALS GOOGLE_APPLICATION_CREDENTIALS="$k" GOOGLE_IMPERSONATE_SERVICE_ACCOUNT="$APPLY" ANSWERS=<file> bash scripts/tf_break_glass.sh`.
  What still stands in the way, on purpose or not yet built:
  - **No override.** If the guard refuses the plan, the script stops when the answers come from `ANSWERS` or the run
    impersonates an account. An override is yours, typed in your own Cloud Shell; an agent never types it.
  - **No terminal.** The script reads its one yes from `/dev/tty`, which a session doesn't have, so the agent gives it
    in the `ANSWERS` file, before the plan is made. It runs once with `n` (the change list, nothing applied), you
    approve that list in the session, and it runs again with `y`. The second run plans afresh: nothing binds what it
    applies to the list you read beyond main's commit and the guard. Binding them (the script checking the change
    list's hash) isn't built.
  - **Your `terraform.tfvars`.** The script needs `src/terraform/terraform.tfvars` (the billing account, your email,
    the image), which a session doesn't have. Giving it to a session is your call, each time.
  - **The network.** Terraform downloads its provider and calls Google's APIs; the cloud environment must allow those
    hosts.
  - **The record.** `~/break-glass.log` holds overrides only, so an agent's run writes nothing there. Cloud Audit Logs
    show the apply account as the principal and the agent account as its delegate.
- **Revoke**, all three:

  ```bash
  gcloud iam service-accounts disable "$AGENT" --project="$P"   # every key stops at once; `enable` undoes it
  for k in $(gcloud iam service-accounts keys list --iam-account="$AGENT" --project="$P" --managed-by=user --format='value(name.basename())'); do
    gcloud iam service-accounts keys delete "$k" --iam-account="$AGENT" --project="$P" --quiet
  done
  gcloud iam service-accounts remove-iam-policy-binding "$APPLY" --project="$P" --member="serviceAccount:$AGENT" --role=roles/iam.serviceAccountTokenCreator --all
  ```

  Then clear `GOOGLE_CREDENTIALS` in the cloud environment. The last command fails when there is no grant: nothing to
  remove.

**After this change merges, re-apply the bootstrap once** (the owner, from Cloud Shell), if it was applied before:
the apply account's access to saved plans moves from `objectUser` to a read-and-delete role. By hand (the combined
script's bootstrap step refuses any replace, so it is for a first apply only):
`cd src/terraform/bootstrap && terraform init -backend-config="bucket=coffee-data-tracker-tfstate"`, then
`TF_VAR_billing_account=<from your terraform.tfvars> terraform plan -out=b.plan`, then `terraform apply b.plan`. The plan
shows: create `google_project_iam_custom_role.tf_plan_object`, and replace
`google_storage_bucket_iam_member.tf_apply_plans` (its role changes, so it is replaced); nothing else. If the bootstrap
was never applied, the first run creates everything (56 resources) with the final roles.

**If every `google_cloud_run_v2_job` update fails** (or the usage service's) with `Docker-GetManifest
permission_denied` on `artifactregistry.repositories.downloadArtifacts` (Cloud Audit Logs, principal
`registry-coffee-tf-apply@…`): the apply account can't read the image it deploys. Cloud Run asks whoever deploys for
Artifact Registry Reader on the image's repository. The apply account's repository role `tfApplyRepository`
(`tf_repository` in `src/terraform/bootstrap/iam.tf`) holds that role's repository-scoped read permissions, on the
`registry-coffee` repository only, since the change that added them. Re-apply the bootstrap once, by hand, from the
repository's root in Cloud Shell:

```bash
cd src/terraform/bootstrap && terraform init -input=false -lockfile=readonly -backend-config="bucket=coffee-data-tracker-tfstate" &&
  b="$(sed -n 's/^[[:space:]]*billing_account[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' ../terraform.tfvars)" &&
  { [ -n "$b" ] || { echo "no billing_account in ../terraform.tfvars" >&2; false; }; } &&
  export TF_VAR_billing_account="$b" && terraform plan -input=false -out=b.plan && terraform show b.plan &&
  read -r -p "apply exactly this plan? [y/N] " a && [ "$a" = y ] && terraform apply b.plan; rm -f b.plan; unset TF_VAR_billing_account b a
```

Read the plan before the yes: `0 to add, 1 to change, 0 to destroy`, an update in place of
`google_project_iam_custom_role.tf_repository` (its title and permissions), and nothing else. That holds when the
bootstrap was current with main before this change (the `tfApplyPlanObject` re-apply above and the collector's grants
below included). If the plan shows anything but that 1 update, a replace included (a pending `tfApplyPlanObject`
re-apply replaces `google_storage_bucket_iam_member.tf_apply_plans`), answer no and ask first. Then run
`terraform-apply` again from main. `bash docs/ingestion/final-shell-run.sh` reaches the same plan at its step 6, but
only after steps 1 to 5, which plan and apply the main root from Cloud Shell; use it only when the main root has
nothing pending (its step 3 then shows no changes). If a further denial names another `artifactregistry.*` read
permission, add it to `tfApplyRepository` the same way (and to `tests/test_bootstrap_roles.py`); the predefined Reader
role on this one repository is the documented fallback.

**If a log-based alert policy fails to create** (a `condition_matched_log` alert, such as
`google_monitoring_alert_policy.usage_dropped[0]`) and Cloud Audit Logs show, for principal
`registry-coffee-tf-apply@…`, `google.monitoring.v3.AlertPolicyService.CreateAlertPolicy` with `Permission
'logging.notificationRules.create' denied on resource '//logging.googleapis.com/projects/<project>/locations/global'`:
Logging creates a notification rule under every log-based alert policy, and creating one needs
`logging.notificationRules.create` on the project, which `roles/monitoring.alertPolicyEditor` doesn't hold. The apply
account's logging role `tfApplyLogExclusions` (`tf_log_exclusions` in `src/terraform/bootstrap/iam.tf`) holds
`logging.notificationRules.create`, `.get`, `.list` and `.update` since the change that added them; no `.delete`, like
its exclusions (the guard refuses deletes). The log-based alerts in `alerts.tf` (`errors`, `ingest_schedule_failed` and,
with `email` on, `email_not_sent`) were made from Cloud Shell before the pipeline existed, which is why only a new one
fails; switching `email` on later is another log-based create through the pipeline, which this now allows. If a later
update of a log-based alert (a changed condition, say) is denied on another `logging.notificationRules` permission,
`.delete` most likely, add it to `tfApplyLogExclusions` the same way (and to `tests/test_bootstrap_roles.py`). The plan
account needs nothing new: it reads alert policies through `roles/monitoring.viewer`. Re-apply the bootstrap once, by
hand, from the repository's root in Cloud Shell, with the same command block as the `Docker-GetManifest` entry just
above:

```bash
cd src/terraform/bootstrap && terraform init -input=false -lockfile=readonly -backend-config="bucket=coffee-data-tracker-tfstate" &&
  b="$(sed -n 's/^[[:space:]]*billing_account[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' ../terraform.tfvars)" &&
  { [ -n "$b" ] || { echo "no billing_account in ../terraform.tfvars" >&2; false; }; } &&
  export TF_VAR_billing_account="$b" && terraform plan -input=false -out=b.plan && terraform show b.plan &&
  read -r -p "apply exactly this plan? [y/N] " a && [ "$a" = y ] && terraform apply b.plan; rm -f b.plan; unset TF_VAR_billing_account b a
```

Read the plan before the yes: `0 to add, 1 to change, 0 to destroy`, an update in place of
`google_project_iam_custom_role.tf_log_exclusions` (its title, and the four `logging.notificationRules` permissions
added), and nothing else: the role keeps its id and its existing grant (`tf_apply_custom["log_exclusions"]`), so no new
role or grant is created. That holds when the bootstrap was current with main before this change (the
`tfApplyRepository` re-apply above included); if that one is still pending, the plan also shows its update of
`google_project_iam_custom_role.tf_repository` (`0 to add, 2 to change, 0 to destroy`). Anything else, a replace
included: answer no and ask first. Then run GitHub's `terraform-apply` again from main, signed in as the main account
(never `jtouleyrou`, whose start the workflow refuses): Actions → terraform-apply → Run workflow, branch `main` (it runs
only on main); `jtouleyrou` approves it as usual. That run is for what the failed run left: its plan shows the alert
policy alone, `1 to add, 0 to change, 0 to destroy`. Custom-role changes can take a few minutes to reach every check: if
the same denial comes back at once, wait and run it again.

**The `terraform-apply` environment** (made once by the owner; these steps are the record, and the way back if it is
deleted or changed). `jtouleyrou` needs read access to the repository first (Settings, Collaborators). Then, signed
in as the owner, Settings, Environments, New environment, `terraform-apply`:
1. Required reviewers: on, `jtouleyrou` alone. Prevent self-review: on.
2. Allow administrators to bypass configured protection rules: off.
3. Deployment branches and tags: Selected branches and tags, add the rule `main` (branch).
4. No wait timer, no environment secrets or variables: the workflow uses repository ones.

The apply job reads these back and refuses if any differs.

**Revoking the pipeline's access**, fastest first:
- stop applies at once: `gcloud iam service-accounts disable registry-coffee-tf-apply@coffee-data-tracker.iam.gserviceaccount.com`
  (and `registry-coffee-tf-plan@...` for plans); `enable` undoes it;
- or turn off the sign-in from GitHub:
  `gcloud iam workload-identity-pools providers disable github --workload-identity-pool=github-tf-apply --location=global`
  (`github-tf-plan` for plans);
- for good: remove the resources from `src/terraform/bootstrap/` and apply it from Cloud Shell, after
  `terraform plan -destroy` shows exactly what goes; then delete the repository variables `GCP_TF_*` and
  `TF_PLANS_BUCKET`.

### Deleting a person's data

The privacy policy promises deletion within 30 days of a request.

1. In the app, turn the account off: Setup → Invite someone → the person → Turn off account. That ends their
   sessions and refuses their sign-in, so the running app can't write anything for them while their files go.
2. With `HF_TOKEN` and the three dataset variables set (as for the weekly run):

   ```bash
   uv run coffeedata delete-user maya --dry-run   # lists every file that would go
   uv run coffeedata delete-user maya
   ```

3. Deploy again (or restart the service) right away, so the app forgets the turned-off account. Until then,
   don't turn the account back on. Don't run `delete-user` while the weekly job is running: it rewrites the
   same exports.

It removes every version of that person's shots, bags, equipment, coffee ratings, answers to their picks, photos,
account and invites, and rewrites the private exports that carry their rows (`marts/fct_shot.parquet`,
`marts/mart_bag.parquet`) without them, so the app can't load them back when it starts: one commit per dataset. It refuses the owner's own account, and an account that
isn't turned off (`--force` skips that check when the app isn't running). The main and photo datasets' version
history still holds the old commits, as the policy says. The users dataset's history is squashed afterwards, so the
person's email (sealed) goes from its history too.

To delete only someone's "Your next bag" ratings and answers and keep their account (on and signed in), run
`uv run coffeedata delete-user maya --only-recs`, with `--dry-run` first. No turn-off and no redeploy are needed:

- It first records the erasure in the users dataset (`recs_erasures`: who, when, and the rating ids that went) and
  publishes it.
- It waits 3 minutes, longer than an upload the app started before the erasure can take. Then it deletes every
  version of their `ratings` and `rec_responses` files.
- The running app reads that record again before every rating and answer it reads or writes, reusing a read for
  at most 5 seconds. Nothing of theirs from before it can be undone, resent or merged back, and they take part
  again only by joining the test again.
- The app also checks every upload: any staged rating or answer of theirs is deleted instead of sent.
- The full deletion removes the erasure record too.

Both forms list any source with no files yet ("nothing to delete"). If a source can't be read, or a dataset's
folders can't be listed, or `HF_TOKEN` isn't set (the reads use it, not a cached login), they stop with an error
before deleting anything.

## Email

_Last verified against the code: 2026-11-08 (PR #134, after the final review). Check it again whenever
`app/mail.py`, `app/accounts.py`'s email section or `src/terraform/` change._

Email recovery (docs/app/signup-ux-spec.md §4, §5): members can add an email, confirm it from a link, and reset a
forgotten password from `/forgot` with their username or email. The app sends four emails, verify, reset,
password changed and email changed, through [Resend](https://resend.com), inside the request that asks for them
(Cloud Run gives an instance no CPU after its reply), with one exception: the reset link from `/forgot`. Its reply
mustn't say whether a link went, so the send starts during the reply's fixed 2 s floor and the reply doesn't wait for
it (`mail.later`, at most 4 at once and 16 in flight; past that, new ones are dropped). A send slower than the floor
carries on after the reply with little CPU: it can arrive late, or be lost if the instance stops first, and the
person can ask again (3 an hour). Every send, all its tries included, is cut off after 10 s: with slow tries that
leaves room for two, while quick failures still get all three. Each way a send fails, is cancelled or is dropped is
logged at WARNING or above, so the "email not sent" alert sees it; a send cut off by the instance stopping logs
nothing and doesn't alert. Until `EMAIL_KEY` and `RESEND_API_KEY` are both set, the
email features are hidden: no email field, no marketing box, and `/forgot` shows only "ask the person who invited
you". The app starts either way.

| What | Where | Value |
|---|---|---|
| `EMAIL_KEY` secret | Secret Manager: always exists, mounted when `email = true` | 32 random bytes, base64. Keep a copy offline (a password manager): without it no stored email can be read |
| `RESEND_API_KEY` secret | Secret Manager: always exists, mounted when `email = true` | A Resend key with "Sending access", limited to the sending domain |
| `email` | `terraform.tfvars` | `true` mounts the two secrets and adds the "email not sent" alert; `false` only unmounts them |
| `EMAIL_FROM` env var (optional) | Cloud Run | Default `registry.coffee <hello@send.registry.coffee>`; set it only if the Resend domain differs |
| `SUPPORT_EMAIL` env var (already set) | Cloud Run | The reply-to address of every email |
| DNS records | the registrar, by hand | Resend's DKIM `TXT`, the SPF `TXT` and `MX` for the sending subdomain, and DMARC (below) |

### Turning email on

1. **Resend.** Make an account and add the domain `send.registry.coffee` (a sending subdomain keeps the root
   domain's reputation apart). In the domain's settings, turn **off** open tracking and click tracking: the emails
   carry no pixels and their links go straight to the app.
2. **DNS**, by hand, like the app's CNAME. Copy each record exactly as Resend shows it:
   - the DKIM `TXT` record (`resend._domainkey…`);
   - the SPF `TXT` record and the `MX` record for the bounce subdomain;
   - DMARC at `_dmarc.registry.coffee`: `TXT` `v=DMARC1; p=none; rua=mailto:<SUPPORT_EMAIL>`. Read the reports for
     two weeks, then raise it to `p=quarantine`. Gmail asks every sender for SPF or DKIM, and bulk senders for
     DMARC too.

   Wait until Resend shows the domain as verified.
3. **The key.** In Resend, API Keys → Create: permission "Sending access", domain `send.registry.coffee`.
4. **Secrets, then Terraform.** The two secrets exist from any apply (empty, unmounted). The service reads every
   secret at version `latest`, so they need values before `email = true` mounts them. Nothing below prints a key:

   ```bash
   terraform apply -var-file=ci.tfvars   # with email = false (the default): creates the two empty secrets if they aren't there yet
   (umask 077; openssl rand -base64 32 | tr -d '\n' > email_key.txt)   # copy it into your password manager now
   gcloud secrets versions add EMAIL_KEY --data-file=email_key.txt && shred -u email_key.txt
   gcloud secrets versions add RESEND_API_KEY --data-file=-   # paste the Resend key, then Ctrl-D
   ```

   Then set `email = true` in `terraform.tfvars` and `terraform apply -var-file=ci.tfvars`: it mounts both and adds the alert, and Cloud
   Run makes a new revision.

5. **Check it.** In the app: Setup → Add email, with your own address. The confirm email arrives (check the spam
   folder too); open its link. Sign out, Forgot your password? → your username: the reset email arrives and its link
   works once. Resend's Emails log shows each as delivered.

The privacy policy's update (with `LEGAL_UPDATED`) ships in the same deploy as the email field. Every member then
accepts the new Terms and Privacy Policy once, on `/agree`.

### Sending limits

- **Resend's free tier:** 100 emails a day and 3,000 a month. The app stops at **90 in any 24 hours**
  (`app/mail.py`, `DAILY_CAP`), counting every kind that was sent (a failed send gives its place back), and logs
  "email not sent: the daily limit is reached" past it. Resend's own quota is the hard stop: Resend answers 429
  past it.
- **`/forgot`:** at most 3 requests an hour for one username or one email, 3 an hour for one account however it's
  named, 10 an hour from one IP address, and 20 "no verified email" answers an hour in all. Past any of them the
  reply is the same as for an unknown account and nothing is sent. Every answer takes at least 2 s
  (`FORGOT_FLOOR`), so the reply's timing doesn't say whether a link went.
- **The owner never resets by email** (owner decision, 2026-11-09): `/forgot` answers for the owner like any account
  that can't get a link, and sends nothing. The owner's email, if added, is for notices; the owner's password resets
  with `OWNER_SETUP_CODE` on `/reset`.
- **Verify links:** 3 an hour per account (Send again, and changing the email).
- **"No email came", and the limits.** Because the limits are shared, someone else can use up a name's 3 an hour,
  or the 20 "no verified email" answers an hour in all. A real member is then told "we've sent a link" (or, with
  no email, isn't told to ask you) and nothing goes. If a member reports that, check the logs for a burst of
  `/api/forgot` and make them a reset link on the People screen.
- **What the limits are worth.** They're counted in memory, per instance, and every cold start of this
  scale-to-zero service starts them again. They stop a quick run of guesses from one place and cap how many
  accounts a scan can confirm in an instance-hour. They don't stop a slow scan spread over many addresses and many
  hours. The "no verified email" answer, which says an account exists, is the owner's choice for an invite-only
  app, made knowing that.
- **Links:** a reset link works once, for 30 minutes; a newer one replaces it. It's signed, not stored, so the
  "newer one replaces it" part is kept in memory: after a restart an older link works again until its 30 minutes
  are up. A verify link works once, for 24 hours.

If the cap is hit by real use, Resend's paid tier ($20 a month for 50,000) lifts it: raise `DAILY_CAP` with it.

### Bounces and complaints (weekly, two minutes)

In Resend's dashboard, Emails, filter on **Bounced** and **Complained** for the last 7 days.

- Resend adds hard-bounced and complaining addresses to its suppression list by itself, so they aren't sent to
  again.
- A bounced verify email is usually a typo: the member's Setup row says "not verified yet", and they can fix it
  there. Nothing to do.
- Keep complaints under 0.1% of sends (Gmail's line is 0.3%) and hard bounces under 4%. Over that, stop and look at
  what's being sent before anything else goes.
- Read the DMARC reports (they go to `SUPPORT_EMAIL`) for anyone sending as the domain who isn't Resend.

The app doesn't receive Resend's webhooks yet. If bounces become routine, add a webhook endpoint that marks the
contact unverified.

### Rotating keys

- **`RESEND_API_KEY`:** make a new key in Resend (as in step 3), add it as a new version, then redeploy (run the
  deploy workflow from `main`, or `gcloud run services update registry-coffee --region us-central1` to start a new
  revision). Once an email goes out, delete the old key in Resend. Do it at once if the key may have leaked.
- **`EMAIL_KEY`:** never just replace it: every stored email is sealed under it. At a quiet time, from a laptop
  with `HF_TOKEN` and `COFFEEDATA_USERS` set. Keys go through files, never the command line or the screen:

  ```bash
  umask 077
  gcloud secrets versions access latest --secret EMAIL_KEY > old_key.txt
  openssl rand -base64 32 | tr -d '\n' > new_key.txt      # copy it into your password manager now
  EMAIL_KEY=$(cat old_key.txt) EMAIL_KEY_NEW=$(cat new_key.txt) uv run python -m app.rekey   # prints counts only
  EMAIL_KEY=$(cat new_key.txt) uv run python -m app.rekey --check   # "N of N emails open with this EMAIL_KEY."
  gcloud secrets versions add EMAIL_KEY --data-file=new_key.txt
  gcloud run services update registry-coffee --region us-central1   # restart on the new key at once
  shred -u old_key.txt new_key.txt
  ```

  Between `app.rekey` and the restart, the running app still holds the old key: an email added in that minute is
  sealed under it. Run `--check` again after the restart.
- **If `--check` reports emails that don't open** (an address added mid-rotation, or the wrong key deployed): the
  app treats each as "no email" and logs `an email doesn't open with this EMAIL_KEY` with the user id. With the key
  it was sealed under, run `app.rekey` again from that key to the current one. If that key is gone, the address
  can't be recovered: ask the member to add it again in Setup (adding replaces the unreadable record).

### When the app is slow and `/api/forgot` traffic is high

Every `/forgot` answer that gets past the limits waits until 2 s have passed (an async wait: it holds no worker
thread, so other routes go on), and its send runs in the thread pool. A flood of requests is answered at once once
past the per-IP limit. If the app is still slow:

1. `gcloud logging read 'resource.type="cloud_run_revision" AND jsonPayload.route="/api/forgot"' --limit 50 --freshness 1h`
   shows the volume and where it's from.
2. Many addresses at a low rate each are what the in-memory limits don't stop. Lower `FORGOT_PER_IP` or
   `NO_EMAIL_PER_HOUR` (app/accounts.py) and deploy, or turn email off (`email = false`) until it passes: members
   can still get a reset link from you.

### When Resend is down or refusing

**Quick checklist** for the "email not sent" alert (severity: a member can't recover their password by email; the
owner's reset link still works, so nobody is locked out):

1. `gcloud logging read 'resource.type="cloud_run_revision" AND jsonPayload.logger="app.mail"' --limit 20 --freshness 1d`
   says which: "the daily limit is reached", or a stack trace ending in Resend's status.
2. Resend's status page and its Emails log.
3. Act on the status: a `429` is Resend's rate limit or its daily quota (wait for tomorrow, or move to the paid
   tier); any other 4xx is the key (rotate it, above) or the domain (DNS changed, the domain no longer verified); a
   5xx or a timeout is Resend itself (each send was tried 3 times).
4. Check it's fixed: request a reset for your own username and see it arrive.

- **What people see meanwhile:** `/forgot` gives its usual reply, but no email arrives; a new member still joins,
  without a confirm email. Every unsent email logs "email not sent" at ERROR (the daily cap at WARNING), with
  Resend's status code and never the address.
- **Meanwhile:** the owner makes reset links on the People screen, as before email. Members can press "Send again"
  in Setup once it's back. Links that weren't sent don't need cleaning up: they expire.
- **For a long outage:** Postmark is the planned swap (spec §5). A `PostmarkMailer` is one class beside
  `ResendMailer` in `app/mail.py`, with its own key and DNS records.
- **To turn email off:** set `email = false` and apply. That unmounts both secrets and the features hide again.
  The secrets and their versions stay in Secret Manager (Terraform never destroys them), so stored emails come
  back when it's on again.

### Members' emails

- Stored only sealed (AES-256-GCM, `app/contacts.py`), in the users dataset's `contacts` table, with a keyed hash
  for lookup. Nobody reading the dataset sees an address. The app shows a member their own email, and the owner
  every member's, on the People screen.
- Removing or changing an email (both need the member's current password, and the old address is told), and
  `delete-user`, delete every file of the record in one commit, then squash the users dataset's history
  (`HfApi.super_squash_history`), so no old revision holds it. A squash is tried 3 times, then logged at ERROR.
- **If a commit fails.** The member is told it failed ("Something went wrong on our side. Try again."), and the
  dataset is as it was. The delete list waits in the staging folder (`deletes.pending.json`) and goes with the next
  commit on that instance. Staging is in the instance's memory, so the list is lost if the instance stops first.
  For that, every start checks the dataset: contact files from a member's older email (a different lookup hash
  from the current record's) are deleted in one commit and the history squashed. The log line is "deleted contact
  files left from changed emails".
- Logs never carry an address or a link: only which email it was and the user id.

**Roaster insights.** No report has been sold yet. The privacy policy lets a member turn off "Include my shots and
bags in roaster insights" (Setup → Account; on by default). The choice is in the latest `consents` row per member (`insights`, `insights_at`,
`insights_version`; null means never changed, which counts as on). There's no export job yet. When there is, it
must leave out every member with `insights = false` (`Accounts.insights_excluded()`), and keep a record of each report
it releases, as the policy says.

## Usage

Anonymous search, filter and click-out counts (the analytics design) go to a small service of their own,
`registry-coffee-usage` at its own run.app address (`src/terraform/usage.tf`, `app/usage.py`), never to the app: the
app is same-site with registry.coffee, so a beacon to it would carry the session cookie. The address is Cloud Run's
deterministic one, `https://registry-coffee-usage-<project number>.us-central1.run.app` (output `usage_url`), with no
custom domain, DNS record or domain verification; the page scripts read it from `config/usage.toml` (`collector_url`,
empty until the service exists, and then the pages send nothing). The collector answers every `POST /e` with an empty
204, masks the caller's IP (IPv4 /24, IPv6 /40) before anything is kept, and appends events to the private dataset
`jtouley/coffee-usage` (`events/day=YYYY-MM-DD/batch=<id>.parquet`): at most once a minute, inside the request that
finds 200 events waiting or the oldest 15 minutes old, and at shutdown. It logs counts and nothing else ("Reading the
collector's log" below); Cloud Run's own request log for it, which holds full IPs and user agents, is excluded from
the `_Default` sink. The alert "usage events dropped or lost" emails the owner when a line logs at WARNING (a limit
dropped events, a write or publish failed) or ERROR (events lost).

| What | Where | Value |
|---|---|---|
| `usage_enabled` | `ci.tfvars` (a PR) | `true` creates the service, its public invoker, its request-log exclusion and its alert; `false` (the default): only its account and the empty secret |
| `usage_image` | `ci.tfvars` (a PR) | The app's image from a deploy run on main, by digest (`<GCP_IMAGE>@sha256:<64 hex>`); required (with `usage_token`) once `usage_enabled` is on: a Terraform precondition refuses the service without both |
| `usage_token` | `ci.tfvars` (a PR) | `true` mounts `USAGE_HF_TOKEN` as `HF_TOKEN`; `false` (the default) leaves the collector unable to publish |
| `USAGE_HF_TOKEN` secret | Secret Manager: always exists | A fine-grained Hugging Face token with write access to `jtouley/coffee-usage` only |
| `collector_url` | `config/usage.toml` (a PR) | `usage_url`'s value once the service exists |
| `usage_dataset` | variable | `jtouley/coffee-usage` |

**Limits** (`app/usage.py`), counted in the flush line when they drop anything: 600 events a minute and 10,000 a
day per masked prefix (a /24 or /40 can be a whole carrier's NAT pool or a Private Relay egress); 6,000 a minute and
200,000 a UTC day per instance (at most two); 20,000 events in memory and 50,000 written but unpublished.

### Reading the collector's log

Logs Explorer: resource "Cloud Run Revision", service `registry-coffee-usage`, `jsonPayload.logger="app.usage"`. Three
lines, counts only (never an event, an address, a prefix or a header); the same numbers are in `jsonPayload` under
the names in brackets.

| Line | When | The question it answers |
|---|---|---|
| `usage start: nothing waiting (an instance starts empty); 3 origins allowed, 1 proxy hops, publishes to a remote dataset, token set` | Once per instance (a cold start) | Did an instance start, and can it publish? `NO token: nothing can be published` means `usage_token` is off or the secret has no version |
| `usage flush: 4 requests, 1 refused (foreign_origin 1); 5 events accepted, 1 rejected (invalid 1), 5 published, 0 waiting` | One per flush window in which any request to `/e` arrived, all-zero windows included | Is it receiving anything, and what became of it? |
| `usage shutdown: 5 events published by the last flush, 0 lost; since start: 4 requests, 5 events accepted, 5 published` | Once per instance, when Cloud Run stops it (SIGTERM) | What did the last flush publish, what was lost and why, and what did this instance do in all? |

A fourth line, `usage receive failed: <error type> (1 request dropped by the collector itself)`, is logged at ERROR
the moment the collector itself fails on a request, without waiting for a flush; the window's flush line then counts
it as `error`.

In the shutdown line, **lost** is every accepted event that was not published and not already reported lost by a flush
line, wherever it was: in memory, written but not committed, or in the hands of a last flush that ran out of time
(`lost_in_flight`). Any loss is at ERROR. A flush that finishes its commit in the last two seconds after that line is
still counted lost: the line errs towards alerting.

In a flush line: **requests** (`requests`) is every request to `/e`; **refused** (`refused`) is requests dropped whole,
whose events were never read: `foreign_origin` (an Origin that isn't ours, a missing one too: a curl, a scanner, the
check below), `opted_out` (Global Privacy Control or Do Not Track), `too_large`, `bad_body`, `aborted` (the client went
away), `not_post`, `error` (the collector itself failed: the line is at ERROR, and the `usage receive failed` line before
it names the exception's type);
**accepted** (`accepted`) is events kept; **rejected** (`rejected`) is single events dropped: `invalid` (the schema
refused it: a page and a collector that disagree, so check `usage_image` is as new as the site), `no_address` (no
public client address in `X-Forwarded-For`), and the limits `rate_limited`, `ceiling`, `daily_cap`, `overflow`,
`staged_full`; **published** (`published`) is events committed to the dataset by this flush; **waiting** (`waiting`)
is events still in memory or written but not yet committed. A failed write or publish ends the line with `write
failed (<error type>)` or `publish failed (<error type>)`, and lost events with `N lost`.

What the log says about an empty dataset:

- **No line at all:** no instance started, so no request of any kind reached the service. The pages aren't sending
  (an empty `collector_url`, a site built before it was set, a CSP that doesn't name it) or nobody visited.
- **A start line, then nothing yet:** something started an instance: a beacon, or any other request (a scanner's
  `GET /` does too). Only the flush line says whether a request reached `/e`. A lone visit is published when the
  instance stops (Cloud Run stops an idle instance within about 15 minutes), or by the next request that comes 15
  minutes after it.
- **A start line and never a shutdown line:** the instance was killed without SIGTERM (out of memory, a crash);
  whatever it held is gone and nothing could say so.
- **Flush lines with requests but `0 events accepted`:** everything is being refused or rejected, and the line names
  the reason.
- **`accepted` above zero, `published` zero:** the line is at WARNING and names the failure; `waiting` is what the next
  flush retries.

The log says what one instance received. Whether events are arriving in the dataset at all is checked each Tuesday
by `.github/workflows/usage-health.yml`, which opens a `prod:usage-events` triage issue when the dataset holds no
event file or its newest is more than three days old (`docs/TRIAGE.md`, `docs/usage/README.md`).

### The apply account's grants for the collector

The main root manages the collector's account (from the first apply after `usage.tf` merged, with `usage_enabled` off:
the plan and apply accounts can already manage it and the empty secret). Before `usage_enabled` can be turned on, the
apply account must be able to act as that account, to write the one log exclusion and to create the loss alert's Logging
notification rule (`logging.notificationRules.create`, `.get`, `.list`, `.update`: the alert is log-based), and the plan
account to read the exclusion. They are in `src/terraform/bootstrap/iam.tf` (`tfApplyLogExclusions`, which holds both
the exclusion and the notification-rule permissions, `tfPlanLogExclusions`, and `usage` in `tf_apply_acts_as`). Give
them **after** that first apply has made `registry-coffee-usage`, in one of two ways:

- **Re-apply the bootstrap root** from Cloud Shell, as it was applied before (plan, read it: two custom roles, three
  grants, nothing else changes; apply).
- **Or in the Cloud Console**, the same grants by hand:
  1. IAM & Admin → Roles → Create role: ID `tfApplyLogExclusions`, title "Terraform apply: log exclusions and
     log-based alerts' rules", permissions `logging.exclusions.create`, `.get`, `.list`, `.update` and
     `logging.notificationRules.create`, `.get`, `.list`, `.update` (the collector's alert is log-based). Again: ID
     `tfPlanLogExclusions`, title "Terraform plan: read log exclusions", permissions `logging.exclusions.get`,
     `.list`.
  2. IAM & Admin → IAM → Grant access: principal `registry-coffee-tf-apply@<project>.iam.gserviceaccount.com`, role
     `tfApplyLogExclusions`; then principal `registry-coffee-tf-plan@…`, role `tfPlanLogExclusions`.
  3. IAM & Admin → Service accounts → `registry-coffee-usage` → Permissions → Grant access: principal
     `registry-coffee-tf-apply@…`, role Service Account User.

  The next bootstrap apply then finds the two roles already there: import them first (`terraform import
  google_project_iam_custom_role.tf_log_exclusions projects/<project>/roles/tfApplyLogExclusions`, and the same for
  `tf_log_exclusions_reader` with `tfPlanLogExclusions`); the grants need no import.

**Deploying it.** Terraform runs the collector, like the ingest jobs; the deploy workflow never touches it. Every run
of `deploy.yml` on main builds the app's image, pushes it by digest and attests it (the `attest` job); the collector
is the same image with `COFFEEDATA_APP=app.usage`. To deploy a version, open a PR that sets `usage_image` in
`src/terraform/ci.tfvars` to that run's `<GCP_IMAGE>@sha256:<digest>` (the "Build and push" step names it; check it
with the provenance command in "On Cloud Run" above, which pins the signer, the build config and main, or its
`deploy.yml` form for an image signed before `attest.yml`). Merge it, then apply through GitHub ("Changing the
infrastructure"). The variable refuses anything but the app's repository by digest, and the plan guard's image check
covers the service. `deploy.yml` tags the digest `ci.tfvars` pins `pinned-usage-<12 hex>`, so the
registry's cleanup keeps it.

### Turning usage on

Through GitHub, except where marked. Each `ci.tfvars` change is a PR, then the GitHub apply.

1. **Outside GitHub, once:** on Hugging Face, make the private dataset `jtouley/coffee-usage` and a fine-grained
   token with write access to that one dataset (Hugging Face has no write-only token: it can read that dataset too,
   and nothing else). Then in the Cloud Console, **Security → Secret Manager → `USAGE_HF_TOKEN` → New version**:
   paste the token.
2. **The grants** above, after the first apply has made the collector's account. Until then leave `usage_enabled`
   off: the apply would fail partway.
3. `usage_enabled = true`, `usage_token = true` and `usage_image` pinned, in one PR. The apply makes the log exclusion
   first, then the service, its invoker and the alert.
4. `collector_url` in `config/usage.toml` set to `usage_url` (the apply's output, or the service's URL on its Cloud
   Run page), in a PR: from then on the pages send events.
5. **Check it.** A POST to `<collector_url>/e` with any body gets `204`, as does any other method on `/e`
   (`GET <collector_url>/health` answers 200, and any other path 404; `/healthz` is for the startup probe only,
   since Google's front end answers paths ending in `z` itself); the service's log shows a `usage start` line at once
   if the POST started a new instance (a warm one logged it earlier) and, at its next flush or when the instance
   stops, `usage flush: 1 requests, 1 refused (foreign_origin 1); 0 events accepted, ...` ("Reading the collector's
   log").

## Using it on the phone

- **Install:** open the app's address in Chrome on Android and use "Add to Home screen". It runs full screen and stays
  signed in like a normal tab.
- **Offline:** every write waits in the phone's outbox (IndexedDB) until the server acknowledges it, so a shot saved
  with no signal syncs later. The service worker keeps the last copy of Today, Log shot, New bag, Coffees, a coffee
  and History, so those open offline; other pages show "No connection". A bag photo taken offline waits too and is
  read when it syncs. Signing out deletes the kept pages.
- **Left-handed:** Setup → Steppers → Left moves the − and + buttons to the left edge.
- **Bag photos** are shrunk to 1600 px with their EXIF removed, then kept, one Parquet file each, in the private
  `COFFEEDATA_PHOTOS` dataset. Only their owner can see them.
