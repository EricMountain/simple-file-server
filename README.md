# simple-file-server

A private, single-user file browser: a local tree is synced to S3 and browsed and
downloaded through CloudFront at a domain of your choosing.

```
Browser ─▶ CloudFront ─┬─ /login/*  → S3 (public: the login form)
                       ├─ /auth/*   → Lambda function URL (OAC): challenge, login, logout
                       └─ /*        → S3, REQUIRES CloudFront signed cookies
Laptop ── tools/sync.py (sync role) ─▶ S3 files/*  +  _index/manifest.json
```

Access control is enforced by CloudFront itself (a trusted key group on the default
behaviour). No code runs on the download path. The Lambda only checks credentials
and issues the cookies.

## Login: passphrase + grid code

- **Passphrase:** constant, stored as an scrypt hash.
- **Grid code:** different at every login. The page shows a random 5×5 grid of digits
  (each digit appears 2–3 times). Your secret is an *ordered pattern of 4–8 cells*,
  e.g. "A1 E1 E5 A5 C3" (the four corners clockwise, then the centre). You type the
  digits currently in those cells.

A keylogger alone gets the passphrase plus a code that is useless next time. A
screen recorder alone sees the grid but not the passphrase. Someone with **both**
can recover the pattern after about 2 observed logins; that's the accepted limit.
If you suspect it, change the pattern: `make pattern`.

**Turning the grid code off:** set `grid_code = false` in `terraform.tfvars` and
`make apply`. Login then takes the passphrase alone and the page hides the grid.
No pattern needs to be stored; set the passphrase with `make passphrase`. With it
off, a keylogger alone is enough to get in, so keep `alert_email` set.

Other properties:

- **Challenges:** each one works once, for 120 s.
- **Errors:** every failure takes ≥ 1 s and returns the same error.
- **Lockout:** after 5 consecutive failures, logins are refused for 1 min. The lock
  doubles with each further failure, up to 1 h.
- **Sessions:** cookies last 2 h (`session_hours`). They aren't tied to an IP address.
  Setting `bind_session_to_ip = true` ties them to your IPv4 address, at the cost of
  disabling IPv6 and logging in again whenever your network changes.
- **Alerts:** with `alert_email` set, you get an email on every login and on lockout.

**Choosing a pattern:**
- Use a shape you can recall, not a full row or column.
- Revisiting a cell is allowed.
- Practise offline with `make practice`.

## Deployment-specific settings: `private/`

Everything that names one deployment lives in `private/`, which is its **own git
repository** and is ignored by this one:

```
private/
├── config.mk          site ID, AWS profile and region, sync source (included by make)
├── terraform.tfvars   domain, hosted zone, region, alert email  ← symlinked into terraform/
├── backend.hcl        state bucket                              ← symlinked into terraform/
├── bootstrap.tfstate  state of terraform/bootstrap (written by make bootstrap)
└── keys/              cloudfront_public.pem (the private half is gitignored and short-lived)
```

`private.example/` is the template. For a new deployment: `cp -R private.example
private && git -C private init`, then fill in the values. For an existing one, clone
its private repository to `private/`. Then run `make link`; `make init`, `plan` and
`apply` also do this.

## Several sites in one AWS account

Each site has a **site ID** (`TF_VAR_site_id` in `private/config.mk`, e.g. `nat`; at
most 20 characters, to keep bucket names within S3's 63). It goes into every AWS
resource name: `sfs-<site id>-…` for the bucket, state
bucket, distribution policies and key group, Lambda, table, secret, roles and alert
topic. Two sites therefore share nothing that this project creates. Their state lives
in different buckets, so applying one can never touch the other.

Both buckets live in S3's **account-regional namespace**: their names end in
`-<account id>-<region>-an`, e.g. `sfs-nat-tfstate-123456789012-eu-west-3-an`.
No other AWS account can create such a name, so it can't be taken before you create
it, nor re-registered by someone else if you ever delete it.

To run another site, use **another clone** of this repository, with that site's
private repository in its `private/`. Terraform's working directory, the symlinks and
`terraform output` are per clone, so a clone serves exactly one site.

`make` checks that `backend.hcl` names the state bucket for the configured site ID.

What sites in one account still share is outside this project:
- the Route 53 hosted zone (each site only adds its own records);
- account quotas, such as Lambda concurrency and the CloudFront distribution count;
- your admin profile.

Choose the site ID before the first `make bootstrap`. Changing it later means
creating a new site and moving the files across.

## First-time setup

Prerequisites: Terraform ≥ 1.17, AWS CLI, `uv`, `openssl`, Node (tests only).
Run everything through `make`, which picks up the profile from `private/config.mk`.

```sh
make bootstrap      # state bucket (once); its name must match private/backend.hcl
make init
make keys           # CloudFront signing key pair, in private/keys/
make apply          # ~5–10 min (certificate + distribution)
make push-key       # private key → Secrets Manager, local copy deleted
make credentials    # passphrase + grid pattern (or `make passphrase` if the grid is not required)
make deploy-web     # login page + browser app
```

Commit `private/keys/cloudfront_public.pem` and `private/bootstrap.tfstate` to
the private repository.

### Sync role

Add a profile for the site's least-privilege sync role (ARN from `terraform output sync_role_arn`). `make sync` uses it by that name unless `SYNC_PROFILE` is set in `config.mk`:

```ini
# ~/.aws/config
[profile sfs-<site id>-sync]
role_arn       = arn:aws:iam::<account>:role/sfs-<site id>-sync
source_profile = <your admin profile>
```

Set `SRC` in `private/config.mk` (or pass `SRC=…`), then:

```sh
make sync           # incremental
make sync-verify    # also lists the bucket and repairs drift
AWS_PROFILE=sfs-<site id>-sync tools/sync.py ~/path --dry-run --bucket <bucket>
```

The sync keeps a SQLite cache in `~/.local/state/simple-file-server/`, so:
- a run with no changes only `stat`s the tree;
- files that were touched but not changed aren't uploaded again.

Local deletions are propagated. The local tree is the reference: the bucket is an
unversioned mirror, not a backup, so files deleted or overwritten there are gone.

To run the sync automatically, use a LaunchAgent that runs
`/path/to/simple-file-server/tools/sync.py ~/path --bucket <bucket>` with
`EnvironmentVariables` `AWS_PROFILE=sfs-<site id>-sync`. Give it a `StartInterval`, or
a `WatchPaths` on the tree.

## Operations

| Task | Command |
|---|---|
| Locked out (lockout clears itself in ≤ 1 h) | `make unlock` |
| Change passphrase and pattern, or one of them | `make credentials` / `make passphrase` / `make pattern` (takes effect within 5 min) |
| Forgot pattern | `make show-pattern` (needs AWS admin access) |
| Log out every session (e.g. lost laptop) | `make keys && make apply && make push-key` |
| Update the web UI | `make deploy-web` |
| Would S3 Intelligent-Tiering pay off? | `make tiering` (settings: `private/tiering.toml`) |
| Auth unit tests | `make test` |

Rotating the key: between `apply` and `push-key`, logins briefly fail. Run the two
back to back.

## Layout

```
terraform/   bucket, CloudFront, DNS, auth Lambda + DynamoDB + secret, sync role
auth/        Lambda (Node 26, no dependencies beyond the runtime's AWS SDK)
web/         index.html + app/ (browser, behind auth), login/ (public)
tools/       sync.py, admin.py (uv scripts; boto3 installed on first run), tiering.py (no dependencies)
private.example/  template for private/ (see above)
```

Bucket keys:
- `files/…`: the tree
- `_index/manifest.json`: the listing, gzipped
- `index.html` and `app/…`: the browser app
- `login/…`: the login page

## Notes and limits

- **Lockout is global.** Someone who knows the URL can keep you locked out by
  failing on purpose. You'd see the alerts. `unlock` and a WAF rate rule on
  `/auth/*` are the remedies if that ever happens.
- **Malware on the browsing device** can take the session cookie or watch both
  factors. No scheme of this kind stops that.
- **S3 server-side encryption** means AWS can technically read the files.
  Client-side encryption is possible, but it costs easy streaming downloads.
- **Synced HTML files** open on the same origin as the app. Only sync content you trust.
- **Storage class:** `sync.py` uploads in S3 Standard. `make tiering` scans `SRC` and
  estimates what Intelligent-Tiering would save there. Its input is local atime and
  mtime, which don't see downloads through the site. State what you know with
  `hot`/`cold` globs in `private/tiering.toml` (template: `private.example/`).
- **Edge caching is disabled** (one user, mostly large files), so a sync is visible
  immediately and no invalidations are needed.
