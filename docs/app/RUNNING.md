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
alerts. A second switch, `admin_control_plane` (`src/terraform/variables.tf`; on in `ci.tfvars` since genesis and `bootstrap-apply` ran), manages the
control plane: the Cloud SQL instance, its database and IAM user, the state and snapshot buckets and their object
grants (`src/terraform/modules/admin_control`). The instance and buckets already exist (the break-glass apply of
2026-12-11), so `admin_control.tf`'s import blocks adopt them, and the database and its user are created; the plan and apply accounts can read and manage them
only once genesis and `bootstrap-apply` have run, and `admin_enabled = true` fails the service's precondition
without the control plane. In order, all through GitHub (the details are in docs/admin/README.md, "The first apply,
in order"):

1. genesis, then the PR that adds `src/terraform/genesis/APPLIED`, then `bootstrap-apply` by hand: the Cloud SQL
   roles, the admin buckets' grants, and the account and sign-in that fill the admin's secrets;
2. a small PR sets `admin_control_plane = true` in `ci.tfvars` (never before step 1: every plan of main would fail);
   its apply imports the control plane, creates its database and IAM user, and grants `registry-coffee-admin-secrets` version adder
   and metadata viewer on the three secrets, with `admin_enabled = false`;
3. Actions → Admin secrets (`.github/workflows/admin-secrets.yml`, environment `terraform-apply`): it fills
   `ADMIN_SESSION_SECRET`, `ADMIN_ENROLL_TOKEN` and `ADMIN_HF_TOKEN`; no value is typed in a shell;
4. a small PR sets `admin_enabled = true` in `ci.tfvars`; its apply makes the service (on Google's sample image),
   the invoker, the deploy account's Cloud Run Developer on it, the domain mapping and the alerts. First,
   `registry-coffee-tf-apply` must be a verified owner of the domain in Search Console;
5. set `GCP_ADMIN_SERVICE`; the next deploy puts the app's image on the admin.

Once the deploy job has pushed the app's image, the same run does two more things, neither of which deploys
anything, and both whether or not the rollout then succeeded:
- `attest` signs build provenance for the app's image (which workflow run and commit made that digest);
- `ingest-image` builds the ingestion jobs' image from the same commit, checks it starts, pushes it beside the
  app's (`.../ingest:<commit>`) and signs its provenance. The jobs run it only once a PR pins its digest in
  `src/terraform/ci.tfvars` (`ingest_image`) and Terraform applies it (`docs/ingestion/RUNBOOK.md` §1). The deploy
  job tags the pinned digest `pinned-ingest-<12 hex>` so the registry keeps it. The start check is small: the CLI's help, the packages the jobs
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
token's `job_workflow_ref` is `attest.yml`, which the condition refuses. `tests/test_deploy_identity.py`
pins the condition's terms and checks that no other job holds `id-token: write` or Google sign-in. A GitHub
environment per deploying job would also separate them, but needs repository settings and an apply in the same
moment as the merge.

`ingest-image` signs its own image as its last step, so GitHub's signing action runs in a job already signed in as
the deploy account; moving that signature to `attest.yml` too would change RUNBOOK §1's signer check (#193).

**Changing this provider or its grant.** The condition and grant above (#191: the repository ids and
`job_workflow_ref`) are applied and match main: the pipeline's plan for #291 shows no change to the provider or the
grant, and its `workload-identity` and `guarded-accounts` guards pass. The main root is applied only by
`terraform-apply.yml`, and its guard refuses any change to a workload identity provider or a grant on the deploy
account. Such a change therefore has no route today, and there is no hand apply for it: don't merge one until the
pipeline has a reviewed path for it (#294: move the deploy pool, provider and grant into the genesis root, with an
exact expected change set, applied by a genesis run under `jtouleyrou`'s approval). Once one is applied, the
provider's mapping and the IAM grant are eventually consistent: a deploy in the next few minutes can fail to sign in
with a 403. Re-run failed jobs, then run `deploy` by hand from main once to check.

### Owner's steps

This first setup is done, and the steps below are its record: don't run steps 4 and 5's applies again, because the
main root is now applied only by `terraform-apply.yml` (Changing the infrastructure, below).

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

**No root is applied from a shell any more: GitHub is the only route.** Every change to any of the three Terraform
roots is a PR, a plan on main, and an apply that waits for the owner's second account, `jtouleyrou`. That approval
is a deliberate pause to read the plan before it applies (the same person, not a second reviewer):

| Root | What it holds | Planned on PRs by | Applied by (environment) |
|---|---|---|---|
| `src/terraform/` | the app, ingestion, usage, admin | `terraform-plan.yml` | `terraform-apply.yml` (`terraform-apply`) |
| `src/terraform/bootstrap/` | what the plan and apply accounts may do: custom roles and their grants | `bootstrap-plan.yml` | `bootstrap-apply.yml` (`terraform-apply`) |
| `src/terraform/genesis/` | who the four pipeline accounts are, their sign-in, state and plans access, the billing grant | (none) | `bootstrap-genesis.yml`, once (`terraform-apply`) |

Older hand Terraform plan and apply commands in this file and in `docs/ingestion/RUNBOOK.md` record how things were
done before; don't run them. Make the same change in a PR, and let the workflow apply it.
`scripts/tf_break_glass.sh` and `docs/ingestion/final-shell-run.sh` (the owner's last shell run) are deleted; git
history keeps them. If GitHub is down, the change waits; to stop the pipeline at once, see "Revoking the pipeline's
access" below (that disables, it applies nothing).

For the main root:

1. **Open a PR.** `terraform-plan.yml` plans it and comments the guard's verdicts and the list of changes (actions
   and addresses, never values). The PR plan is advisory.
2. **Merge.** `terraform-apply.yml` plans main again as the read-only account, with `src/terraform/ci.tfvars` and
   the `TF_VAR_*` repository secrets and variables. It runs the guard (`scripts/tf_plan_guard.py`), saves the plan
   to the private bucket `coffee-data-tracker-tf-plans`, and writes the change list, with IAM changes first, and the
   plan's SHA-256 to the run's summary. Then it waits on the `terraform-apply` environment. No changes, or only
   `template.revision -> null` on the app or admin service (the name gcloud gave the last deploy's revision;
   `tf_plan_guard.py material`): the run ends there, with nothing to approve. Start it as the main account, never as
   `jtouleyrou`.
3. **Approve, signed in as `jtouleyrou`.** Open the run (Actions, terraform-apply) and read its summary: the IAM
   changes, then each resource with the attributes that change (names, never values). Read the commit's diff of
   `src/terraform/` too, and of `.github/workflows/terraform-*.yml` and `scripts/tf_plan_guard.py` if it touches
   them: the approval page shows neither. Then Review deployments, Approve. A run you won't approve: Reject it, so the
   pending run behind it can go ahead. GitHub keeps only the newest pending run (a newer push replaces an older one)
   and ends an unanswered one after 30 days. Approve a merge's apply only once that merge's deploy has finished: the deploy
   renames the app's revision, so an earlier approval is refused as drift (intended); run it again from `main`.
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
  if the bootstrap on main grants this, run bootstrap-apply from main (docs/app/RUNNING.md) and run this workflow again from main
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
- **What to do with a denied permission:** look for it on main in the custom roles (`src/terraform/genesis/iam.tf`,
  the end) and the grants (`src/terraform/bootstrap/iam.tf`). A missing grant of an existing role is a bootstrap
  change: a PR, then `bootstrap-apply` (`jtouleyrou` approves). A permission missing from, or not yet applied to, a
  custom role is a genesis change ("Changing genesis later", below), since only genesis can edit a role. Add it to
  `tests/test_bootstrap_roles.py` too. Then run `terraform-apply` again from main.

For anything else, fix the cause in a PR, or run the workflow again; the new plan shows what is left. A lock left by a
dead runner (every later plan fails at the lock): once you're sure no apply is running, the owner deletes the lock
object, `registry-coffee/default.tflock` in the `coffee-data-tracker-tfstate` bucket (Cloud Console, Cloud Storage),
which changes no resource. If the first plan fails on the budget (`google_billing_budget.monthly`), the plan account's
project-scoped budget role isn't enough: give it `roles/billing.viewer` on the billing account, in the genesis root
(the billing grants live there), by a genesis change.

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
- any change to the deploy, plan or apply account, anything else that names the plan or apply account, a key for
  any account, or a custom role;
- a grant on any resource that names the plan or apply account; one that names the deploy account, except exactly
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

**Not through the main root's pipeline, on purpose:** what its guard refuses; the bootstrap and genesis roots (the
gate is not managed by what it gates: they have their own workflows, below); secret values; DNS. Secret values and
DNS are set by the owner in the console or with `gcloud secrets versions add`; neither is a Terraform apply.

**Residual risk.**
- Google issues the apply token to a job of `terraform-apply.yml` on `main` that runs in the `terraform-apply`
  environment, and to no other workflow there. It can't see who approved.
- An account with admin rights on this repository, including any tool that holds such a credential, could loosen
  the environment's reviewers.
- The workflow's checks are code on `main`. `main`'s ruleset (27800573, as of 2026-12-11) requires a pull request
  and the `test` and `smoke` checks, with no bypass, but no approving review (one maintainer can't approve their own
  PR), so anyone with write access can merge a change to them. The environment approval still pauses each apply.
- What stands in the way:
  - the environment's own required reviewer;
  - the workflow's checks, which fail closed: it applies only when it can verify a `jtouleyrou` approval of this
    run's first attempt, bound to the plan's hash;
  - for this project's agent sessions, a proxy that refuses environment and ruleset changes.
- The proper fix: agents stop using an admin credential. Give them their own account or app with write access and
  no administration.

**No break-glass.** There is no shell route: `scripts/tf_break_glass.sh` and the by-hand plan block are gone. If the
pipeline itself is broken, fix it in a PR; if a fix needs a permission the pipeline doesn't have, it is a bootstrap
change (`bootstrap-apply`) or, for the identities themselves, a genesis change.

**If every `google_cloud_run_v2_job` update fails** (or the usage service's) with `Docker-GetManifest
permission_denied` on `artifactregistry.repositories.downloadArtifacts` (Cloud Audit Logs, principal
`registry-coffee-tf-apply@…`): the apply account can't read the image it deploys. Cloud Run asks whoever deploys for
Artifact Registry Reader on the image's repository. The apply account's repository role `tfApplyRepository`
(`tf_repository` in `src/terraform/genesis/iam.tf`) holds that role's repository-scoped read permissions, on the
`registry-coffee` repository only, since the change that added them. The genesis run applies them: it adopts the role
with its definition from the code (`import~update google_project_iam_custom_role.tf_repository` in
`expected-changes.txt`). After genesis, a role change is a genesis change ("Changing genesis later", below). Then run
`terraform-apply` again from main. If a further denial names another
`artifactregistry.*` read permission, add it to `tfApplyRepository` in a PR (and to `tests/test_bootstrap_roles.py`);
the predefined Reader role on this one repository is the documented fallback.

**If a log-based alert policy fails to create** (a `condition_matched_log` alert, such as
`google_monitoring_alert_policy.usage_dropped[0]`) and Cloud Audit Logs show, for principal
`registry-coffee-tf-apply@…`, `google.monitoring.v3.AlertPolicyService.CreateAlertPolicy` with `Permission
'logging.notificationRules.create' denied on resource '//logging.googleapis.com/projects/<project>/locations/global'`:
Logging creates a notification rule under every log-based alert policy, and creating one needs
`logging.notificationRules.create` on the project, which `roles/monitoring.alertPolicyEditor` doesn't hold. The apply
account's logging role `tfApplyLogExclusions` (`tf_log_exclusions` in `src/terraform/genesis/iam.tf`) holds
`logging.notificationRules.create`, `.get`, `.list` and `.update` since the change that added them; no `.delete`, like
its exclusions (the guard refuses deletes). The log-based alerts in `alerts.tf` (`errors`, `ingest_schedule_failed` and,
with `email` on, `email_not_sent`) were made from Cloud Shell before the pipeline existed, which is why only a new one
fails; switching `email` on later is another log-based create through the pipeline, which this now allows. If a later
update of a log-based alert (a changed condition, say) is denied on another `logging.notificationRules` permission,
`.delete` most likely, add it to `tfApplyLogExclusions` the same way (and to `tests/test_bootstrap_roles.py`). The plan
account needs nothing new: it reads alert policies through `roles/monitoring.viewer`. The genesis run applies the
role's definition, as in the `Docker-GetManifest` entry just above (`import~update
google_project_iam_custom_role.tf_log_exclusions`): the role keeps its id and its existing grant
(`tf_apply_custom["log_exclusions"]`). Then run GitHub's
`terraform-apply` again from main, signed in as the main account (never `jtouleyrou`, whose start the workflow
refuses): Actions → terraform-apply → Run workflow, branch `main`; `jtouleyrou` approves it as usual. That run's plan
shows the alert policy alone, `1 to add, 0 to change, 0 to destroy`. Custom-role changes can take a few minutes to
reach every check: if the same denial comes back at once, wait and run it again.

**The `terraform-apply` environment** (made once by the owner; these steps are the record, and the way back if it is
deleted or changed). `jtouleyrou` needs read access to the repository first (Settings, Collaborators). Then, signed
in as the owner, Settings, Environments, New environment, `terraform-apply`:
1. Required reviewers: on, `jtouleyrou` alone. Prevent self-review: on.
2. Allow administrators to bypass configured protection rules: off.
3. Deployment branches and tags: Selected branches and tags, add the rule `main` (branch).
4. No wait timer, no variables, and no secrets except while a setup run needs one (genesis's one-hour token, the
   admin's two values): `terraform-apply.yml` uses repository ones.

`bootstrap-genesis`, `bootstrap-apply` and Admin secrets run in it too, so there is one environment to keep right. What
each may do is told apart in Google: every sign-in pins its own workflow file on main.
The environment's secrets are not: any job in it can read them once approved. So while a setup secret is set, approve
only the run it is for, and delete it right after.

The apply job reads these back and refuses if any differs.

**Changing the bootstrap** (`src/terraform/bootstrap/`: the grants of the plan, apply and admin accounts; the custom
roles they grant are genesis's). Same shape as the main root, with its own accounts:
1. **Open a PR.** `bootstrap-plan.yml` plans it as `registry-coffee-tf-boot-plan`, which reads the bootstrap's state
   and nothing else, so the plan is made from the state alone (no refresh), and comments the bootstrap guards'
   verdicts and the change list (`<!-- bootstrap-plan -->`).
2. **Merge.** `bootstrap-apply.yml` plans main the same way, runs the guards, saves the plan under `bootstrap/` in the
   plans bucket and writes its SHA-256 and change list to the run's summary. Then it waits on `terraform-apply`.
3. **Approve, signed in as `jtouleyrou`**, after reading the summary and the diff.
4. **The apply job** (`registry-coffee-tf-boot`) refuses unless the environment reads back as set, `jtouleyrou`
   approved attempt 1, the plan is under a day old with no newer bootstrap commit on main, its SHA-256 matches, the
   bootstrap state is unchanged, the guards pass again and a refreshed plan shows the same changes (drift). It applies
   that saved plan and deletes it.

The bootstrap guards (`tf_plan_guard.py check --root bootstrap`):
- `no-delete-or-replace`: nothing destroyed or replaced; nothing forgotten but the 24 addresses genesis adopted (the
  first run after genesis forgets them once: `moved_to_genesis.tf`);
- `genesis-boundary`: only additive grants on the project, the image repository and buckets change: never a custom
  role (they are all genesis's), a pool, provider, account, key, bucket, billing grant, IAM on any service account, or
  a grant to the bootstrap's own accounts;
- `bootstrap-grants`: grants go to the plan, apply or admin account of this project only (the member's project is
  checked); the member and role must be known at plan; no owner, editor, IAM admin, impersonation, key or billing
  role, no genesis-only role, and no project-wide custom role with a sensitive permission (IAM policy, keys, object
  data). The summary lists each custom role's permission changes.

What `registry-coffee-tf-boot` can do, in IAM rather than code (the genesis root grants it; `tests/test_genesis.py`
checks the boundary): grant or remove, on the project, only the roles the bootstrap grants (`projectIamAdmin` in three
bindings, each under a `modifiedGrantsByRole` condition of at most 10 roles, Google's limit); set IAM on the image
repository and the staging and admin buckets (`tfBootstrapResourceIam`); read the project's IAM and the bootstrap
state and its saved plans. It holds no `iam.roles.*` permission, so it can neither create nor edit a custom role:
every custom role the pipeline holds is defined in genesis. It holds nothing on Workload Identity, service accounts
(their existence, keys or IAM), the state or plans buckets' IAM, or billing. **What only the guard and the approval
stop:** the project condition limits roles, not members, so a bootstrap plan could grant a listed role to someone
else (the guard refuses any member but the three pipeline accounts). Read the summary's grants before approving.

**Genesis** (`src/terraform/genesis/`, `.github/workflows/bootstrap-genesis.yml`): the one run that sets up the root
of trust in CI. It replaces the owner's shell applies of the bootstrap.
- **What it does, exactly** (`src/terraform/genesis/expected-changes.txt`; the run refuses anything outside it):
  **63 resources: 27 imported (17 unchanged, 9 updated in place, 1 replaced, new grant first) and 36 created; nothing else deleted
  or forgotten.**
  - Imported unchanged (made by the bootstrap from a shell): the plan and apply accounts, their pools, providers and
    sign-in grants, the plans bucket, their state grants, the apply account's billing grant, and its `actAs` grants on
    four runtime accounts. Terraform calls two of them updates, the billing grant (its account number becomes marked
    sensitive) and the plans bucket (`terraform_labels`, the provider's own record, catches up with the label the
    bucket has); the run accepts those two only while no other value differs.
  - Imported and updated in place: the nine custom roles the bootstrap made, now genesis's, with their permissions as
    the code has them (the bootstrap can no longer edit them).
  - Replaced: the plan account's grant on the plans bucket, which gains a condition (the main root's plans only, not
    `bootstrap/` or `genesis/`). Google treats a condition change as a new grant, so the conditioned one is created
    first and the old one deleted after (`create_before_destroy`): no gap in access.
  - Created: the bootstrap plan and apply accounts (`registry-coffee-tf-boot-plan`, `registry-coffee-tf-boot`), their
    pools, providers and sign-in grants; their bootstrap-state and `bootstrap/` plans grants; the apply account's two
    read roles and three conditional `projectIamAdmin` bindings; the roles `tfBootstrapResourceIam`, `tfPlanCloudSql`
    and `tfApplyCloudSql`; `tfBootstrapResourceIam` on the repository and three buckets; the apply account's `actAs`
    on the admin account, and the deploy account's (deploy.yml puts the app's image on the admin's service, which runs
    as it); and the Play upload key's sign-ins (`src/terraform/genesis/play.tf`): pools
    `github-play-keygen` and `github-play-sign`, their providers, and their grants on `registry-coffee-play-keygen`
    and `registry-coffee-play-sign`. keygen accepts only `play-upload-key.yml` on main, dispatched; sign only
    `android.yml` on main, dispatched, in its sign job (environment `play-upload`). Both pin the repository and owner
    ids, a GitHub-hosted runner, and `workflow_ref` and `job_workflow_ref` to that file (android/README.md).
    And the account that fills the admin's three secrets, `registry-coffee-admin-secrets`, with its pool
    `github-admin-secrets`, provider and sign-in grant (`src/terraform/genesis/admin_secrets.tf`): only
    `admin-secrets.yml` on main, dispatched, in environment `terraform-apply`. Genesis makes this account itself (the
    main root's plan can read the admin's control plane only after genesis), and the main root grants it on the three
    secrets only (docs/admin/README.md, "Deploying").
  - What it grants on must exist first (the run checks all twelve and refuses otherwise): the image repository, the
    staging bucket, the five runtime accounts (`registry-coffee-run`, `-ingest`, `-ingest-sched`, `-usage`,
    `-admin-run`), the deploy account (`-deploy`) and the two Play accounts (`-play-keygen`, `-play-sign`), all made by
    the main root's `terraform-apply` (`-admin-run` in `admin.tf`, `-usage` in `usage.tf`, `-deploy` in `deploy.tf`, the Play accounts in `play.tf`, none behind
    a flag), and the two admin buckets, made by the owner's break-glass apply of the admin control
    plane. If one is missing, run the main root's apply first; genesis never creates them.
- **Before it** (the owner, once): put a one-hour token in the `terraform-apply` environment's secret. In Cloud Shell,
  signed in to `gh` as the main account (`gh auth login`):
  `gcloud auth print-access-token | gh secret set GENESIS_ACCESS_TOKEN --env terraform-apply -R jtouley/coffee-data-tracker`.
  That is the owner's only act outside CI, and the one that can't move into it: genesis gives CI its rights, so CI
  can't have them yet. The token goes from stdin to GitHub's encrypted store; it never sits on the command line or in
  a file.
- **The run:** Actions → bootstrap-genesis → Run workflow, branch `main`, as the main account, right after setting the
  token. `jtouleyrou` approves the plan job (approval 1: run the plan with the token). Read the run's summary (the
  plan's SHA-256 and the expected lines it covers), then `jtouleyrou` approves the apply job (approval 2). The same
  token does both, so approve within about forty minutes of setting it; the apply refuses with under twenty minutes
  left, and then a new run needs a fresh token. To stop: reject approval 2 and delete the secret. GitHub then holds no
  copy, but the token stays valid at Google until its hour ends: no step runs after a rejection to revoke it.
  The apply job checks the environment, two approvals, that `APPLIED` is absent, the twelve targets, the plan's hash,
  the unchanged genesis state, the expected set on the saved and a fresh plan, then applies the saved plan, checks the
  new accounts and providers exist, and revokes the token, also when it fails or is cancelled.
- **If the apply fails part way:** Terraform keeps what it finished in the genesis state. Fix the cause (a PR if it is
  in the code), set a fresh token and start a new run. Its plan must lie within `expected-changes.txt`: what was
  applied counts as already in the state, and the run applies the rest and nothing more. It also accepts what a
  partial apply leaves: a role imported but not yet updated (a plain update), the plans grant's old binding not yet
  deleted (left deposed: its delete), a create that failed part way (tainted: its replacement). Anything else stops
  the run, and the expected lines need a PR. A plan with nothing left is refused: genesis is done, so record it
  (After it, step 2).
- **After it:**
  1. Delete the secret: Settings → Environments → `terraform-apply` → `GENESIS_ACCESS_TOKEN` → Remove (or
     `gh secret delete GENESIS_ACCESS_TOKEN --env terraform-apply -R jtouley/coffee-data-tracker`). The token in it
     expires within its hour. The run also tries to revoke it, but Google answered 400 to that for every Cloud Shell
     token so far, so count on the expiry only.
  2. Merge a PR that adds `src/terraform/genesis/APPLIED` holding the run's URL. From then genesis refuses to run,
     and `bootstrap-plan` and `bootstrap-apply` start running (they skip until it exists). Genesis also refuses on
     its own once every expected change is in its state.
  3. Run `bootstrap-apply` from main once: it forgets the 24 adopted addresses (no change in the cloud) and creates
     the admin's grants pending in the bootstrap.
- **What to note, for debugging later:** the run's URL (in `APPLIED`), the plan's SHA-256 from its summary, and the
  commit it ran (its `expected-changes.txt`).
- **The token's risk, contained:** it carries the owner's full access for at most an hour. It is readable only by a
  job in `terraform-apply`, which runs from `main` only, after `jtouleyrou` approves, with no
  administrator bypass; it is never printed or passed on a command line (curl reads it from a 0600 header file), is
  masked by GitHub and scrubbed from Terraform's error summaries. The run tries to revoke it when the plan fails or the
  apply ends, but Google has refused that for Cloud Shell's tokens (400), so it lives until its hour ends. What remains: code on `main` running in that environment during that hour (anyone who can merge to
  `main` and get `jtouleyrou`'s approval), and GitHub itself.
- **Changing genesis later** (a custom role's permissions, a new role, an identity) is changing the root of trust:
  a reviewed PR that changes the root, records the change in `expected-changes.txt` (a role's permissions: change its
  line to `update <address>`; a new resource: add a `create` line; every other line then reads as already in the
  state) and removes `APPLIED`; then a new run with a new token; then a PR that puts `APPLIED` back with the new
  run's URL.

**Revoking the pipeline's access**, fastest first:
- stop applies at once: `gcloud iam service-accounts disable registry-coffee-tf-apply@coffee-data-tracker.iam.gserviceaccount.com`
  (and `registry-coffee-tf-plan@...` for plans); `enable` undoes it;
- or turn off the sign-in from GitHub:
  `gcloud iam workload-identity-pools providers disable github --workload-identity-pool=github-tf-apply --location=global`
  (`github-tf-plan` for plans);
- the bootstrap's own accounts the same way: `registry-coffee-tf-boot@...` and `registry-coffee-tf-boot-plan@...`,
  pools `github-tf-boot` and `github-tf-boot-plan`;
- for good: a reviewed genesis change that removes them (the identities are the genesis root's), then delete the
  repository variables `GCP_TF_*` and `TF_PLANS_BUCKET`.

Disabling is an emergency stop, not an apply. The genesis root manages these accounts and providers, so a later
genesis change shows the disabled ones as drift: enable them again first, or make the disable part of that change.

### Drift alerts

**What triggers one.** Every Thursday at 19:41 UTC, `terraform-drift.yml` starts `terraform-apply.yml` with
`drift_check` on (you can too: Actions → terraform-drift → Run workflow, or terraform-apply → Run workflow with "Drift
check only" ticked). Its `drift` job plans `main` as the read-only plan account with `-detailed-exitcode`, the plan
job's way. It never applies, never saves a plan for the apply job and never asks `jtouleyrou` for an approval: the
`plan` and `apply` jobs don't run. Exit code 2 (changes) is drift, unless the only change is a deploy's revision name
on the app or admin service (`tf_plan_guard.py`'s `material`, the same rule the plan job uses for "nothing to
approve"): that counts as no drift. The scheduler is a separate file only because the plan account's sign-in condition
(`src/terraform/genesis/main.tf`, `plan_runs`) accepts `terraform-apply.yml` on main when pushed or started by hand,
and never a `schedule` event.

**What the issue means.** On drift the run opens, or updates, the one open issue labelled `terraform-drift`, and
fails, so GitHub's failure email goes out as well. The issue lists the guard's verdicts and each changed address with
the names of the attributes that differ (never values, as in the PR plan comments). Either something changed outside
Terraform (a console edit, a `gcloud` command), or `main` holds a Terraform change that hasn't been applied yet. The
first check with no drift comments on the issue (saying so when only a revision name differed) and closes it. A failed plan also fails the run, but leaves the issue
as it was: the run's log shows the guard's scrubbed summary and the allow-listed reasons. A check run while an apply is
running, or while one waits for `jtouleyrou`'s approval, can report that apply's changes as drift: read the list
against the pending run, and the next check after the apply clears it. A check that can't run (a missing `GCP_TF_PLAN_*`
variable, a cancelled run, a run id the dispatch didn't return) fails `terraform-drift` with its own message, never as
a pass.

**How to respond.** Never fix drift by hand, and never apply outside CI.
- To keep what `main` declares (undo the outside change, or apply what's pending): run `terraform-apply` from main
  and read its plan in the run's summary before `jtouleyrou` approves (Changing the infrastructure, above).
- To keep what is in GCP: change `src/terraform/` to match in a PR, merge it, and approve the apply as usual.
- Then run the check again to close the issue (Actions, `terraform-drift`, Run workflow, from main: not
  `terraform-apply` itself), or let next week's run close it.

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
| `email` | repository variable `TF_VAR_EMAIL` | `true` mounts the two secrets and adds the "email not sent" alert; `false` only unmounts them |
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
4. **Secrets, then Terraform.** The two secrets already exist (empty, unmounted). The service reads every secret at
   version `latest`, so they need values before `email = true` mounts them. Nothing below prints a key:

   ```bash
   (umask 077; openssl rand -base64 32 | tr -d '\n' > email_key.txt)   # copy it into your password manager now
   gcloud secrets versions add EMAIL_KEY --data-file=email_key.txt && shred -u email_key.txt
   gcloud secrets versions add RESEND_API_KEY --data-file=-   # paste the Resend key, then Ctrl-D
   ```

   Then set the repository variable `TF_VAR_EMAIL` to `true` and run `terraform-apply` from main (approved as
   `jtouleyrou`; the main root is applied only by `terraform-apply.yml`): it mounts both and adds the alert, and Cloud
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
account to read the exclusion. The roles (`tfApplyLogExclusions`, which holds both the exclusion and the
notification-rule permissions, and `tfPlanLogExclusions`) and `usage` in `tf_apply_acts_as` are genesis's
(`src/terraform/genesis/iam.tf`); their grants are the bootstrap's (`src/terraform/bootstrap/iam.tf`). Genesis needs
`registry-coffee-usage` to exist first (it checks): run the main root's apply before it.

- **Historical: before the bootstrap pipeline,** the same grants were made in the Cloud Console (no longer done: the
  console is not a route for Terraform-managed settings):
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
