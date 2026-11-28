# Python app on admin.smarter.dev

The Python web app, bot API and workers remain behind the `smarter-dev-website`
service. The ingress accepts only `admin.smarter.dev`; `smarter.dev` is served
by the Cloudflare Worker and has no rule, TLS name or certificate on the
cluster.

Production login (`auth.redirect_base_url`) and Python-owned links
(`ADMIN_BASE_URL`) are on `admin.smarter.dev` (#505). The apex `smarter.dev`
moved to the Cloudflare Worker on Nov 25 2026 and no longer reaches the cluster.

## Now

1. Confirm HTTPS to `admin.smarter.dev` reaches the Python app and presents
   the `admin-smarter-dev-cert` certificate (SAN `admin.smarter.dev` only).
2. Prepare the site service key below after its API role is registered.

## Site service key

After the site memory API and privacy routes land, create a dedicated Skrift
service user (for example `site@smarter.dev`) and assign it a role granting
`site-memory`, `site-privacy`, `site-billing`, `site-search`,
`site-resources` and `site-code`. The owner's role and key scopes must both include these
permissions, because Skrift intersects them when authorizing a request. The API also requires `service_name="site"` exactly. Skrift's
`/admin/api-keys` **New Key** form cannot set the principal type or service
name, so mint this key through `create_api_key`, as the bot-key runbook does.
This is for a first key only: to give the existing key a newly added scope,
don't re-mint; see [Adding a scope to the existing site
key](#adding-a-scope-to-the-existing-site-key).

Run a one-off Job based on `k8s/migrate-job.yaml`, using the same deployed web
image, `smarter-dev-config` and `smarter-dev-migrate-secrets/database-url`.
Replace `<IMAGE_VERSION>` with the deployed image tag. The dedicated owner
and its role must already exist; the snippet checks its effective permissions
before it creates a key. Save this as a private `site-key-job.yaml`:

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: smarter-dev-site-key
  namespace: smarter-dev
spec:
  backoffLimit: 0
  ttlSecondsAfterFinished: 600
  template:
    spec:
      restartPolicy: Never
      containers:
        - name: mint
          image: zzmmrmn/smarter-dev-website:<IMAGE_VERSION>
          workingDir: /app
          command: ["sh", "-c"]
          args:
            - |
              PYTHONPATH=/app uv run --no-sync python - <<'PY'
              import asyncio
              from sqlalchemy import select
              from sqlalchemy.ext.asyncio import async_sessionmaker
              from skrift.auth.services import get_user_permissions
              from skrift.db.models.user import User
              from skrift.db.services.api_key_service import create_api_key
              from smarter_dev.shared.config import get_settings
              from smarter_dev.shared.database import convert_postgres_url_for_asyncpg, create_async_engine

              async def mint():
                  url = convert_postgres_url_for_asyncpg(get_settings().effective_database_url)
                  engine = create_async_engine(url).execution_options(
                      schema_translate_map={None: "skrift"}
                  )
                  try:
                      async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                          owner = await session.scalar(
                              select(User).where(User.email == "site@smarter.dev")
                          )
                          if owner is None:
                              raise RuntimeError("site key owner is missing")
                          required = {"site-memory", "site-privacy", "site-billing", "site-search", "site-resources", "site-code"}
                          permissions = await get_user_permissions(session, str(owner.id))
                          if not required <= permissions.permissions:
                              raise RuntimeError("site key owner lacks required permissions")
                          _, raw_key, _ = await create_api_key(
                              session, owner.id, "site",
                              principal_type="service",
                              service_name="site",
                              scoped_permissions=sorted(required),
                              expires_at=None,
                          )
                          await session.commit()
                          print(raw_key, flush=True)  # sk_...; capture once
                  finally:
                      await engine.dispose()

              asyncio.run(mint())
              PY
          envFrom:
            - configMapRef:
                name: smarter-dev-config
          env:
            - name: DATABASE_URL
              valueFrom:
                secretKeyRef:
                  name: smarter-dev-migrate-secrets
                  key: database-url
```

Run `kubectl -n smarter-dev apply -f site-key-job.yaml`, then read the raw key
once with `kubectl -n smarter-dev logs job/smarter-dev-site-key`. Store it in a
secret manager immediately and delete the Job after capture. This does not
execute code inside a running web or bot pod.

Patch only the `site-api-key` field of the existing `smarter-dev-secrets`
Kubernetes Secret in namespace `smarter-dev`. Follow the safe one-field
rotation procedure in `docs/v2/legacy-sunset/runbooks/01-rotate-bot-key.md`,
substituting `site-api-key` for `bot-api-key`; avoid replacing the entire
Secret or putting the raw key in a shell argument. The Cloudflare Worker
deployment consumes the same key under its own secret configuration; that
deployment is handled separately. Validate the new key against the memory API
before discarding the one-time value.

### Adding a scope to the existing site key

When a new site route needs a scope the existing key lacks (for example
`site-resources`), **do not re-mint**. Add the scope to the existing key in
place: the secret is unchanged, so the Worker's `SKRIFT_SITE_KEY` and the
`site-api-key` Secret field stay as they are and nothing is rotated. The
`site-service` role must already grant the scope (deploy the change that adds
it first), because Skrift intersects the role and the key scopes.

Either open the key in Skrift's `/admin/api-keys/{id}/edit` form and add the
scope, or run a one-off Job built like the mint Job above (same image,
`smarter-dev-config` and `database-url`; name it `smarter-dev-site-key-scope`)
with this script in place of the mint script. It finds the one active site
service key, appends the scope and prints only the key's prefix and scopes,
never a key:

```python
import asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from skrift.db.models.api_key import APIKey
from skrift.db.services.api_key_service import update_api_key
from smarter_dev.shared.config import get_settings
from smarter_dev.shared.database import convert_postgres_url_for_asyncpg, create_async_engine

SCOPE = "site-resources"

async def add_scope():
    url = convert_postgres_url_for_asyncpg(get_settings().effective_database_url)
    engine = create_async_engine(url).execution_options(
        schema_translate_map={None: "skrift"}
    )
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            keys = (
                await session.scalars(
                    select(APIKey).where(
                        APIKey.principal_type == "service",
                        APIKey.service_name == "site",
                        APIKey.is_active.is_(True),
                    )
                )
            ).all()
            if len(keys) != 1:
                raise RuntimeError(f"expected one active site key, found {len(keys)}")
            key = keys[0]
            scopes = key.scoped_permission_list
            if SCOPE not in scopes:
                await update_api_key(session, key, scoped_permissions=[*scopes, SCOPE])
            print(key.key_prefix, sorted(key.scoped_permission_list), flush=True)
    finally:
        await engine.dispose()

asyncio.run(add_scope())
```

`update_api_key` commits. Running it twice is harmless. Check the Job log
shows the new scope, delete the Job, then confirm the Worker's calls to the
new route return 200 instead of 401.

## At cutover

1. Zech adds the admin callback URI to each provider OAuth app **before**
   changing the running app. The `smarter.dev` callbacks no longer matter for
   rollback: Google no longer accepts one, so rolling this change back would
   break Google sign-in:

   | Provider | Add this callback URI |
   | --- | --- |
   | Discord | `https://admin.smarter.dev/auth/discord/callback` |
   | GitHub | `https://admin.smarter.dev/auth/github/callback` |
   | Google | `https://admin.smarter.dev/auth/google/callback` |

   The old `/bot-admin` Discord flow and its `DISCORD_REDIRECT_URI` setting
   were removed (nothing live read them), so no `/bot-admin` callback is needed.
2. In `app.yaml`, set `auth.redirect_base_url` to
   `https://admin.smarter.dev`; `allowed_redirect_domains` is the bare
   `smarter.dev`, which allows the apex and every subdomain (a `*.smarter.dev`
   pattern does not match the apex, so a sign-in returning to
   `https://smarter.dev/...` would be refused). In `k8s/configmap.yaml`, set
   `ADMIN_BASE_URL` to `https://admin.smarter.dev`.
   Leave `SITE_BASE_URL=https://smarter.dev`, `domain: smarter.dev` (the
   passkey relying-party id; changing it orphans enrolled passkeys) and the
   `.smarter.dev` session cookie in place.
3. Deploy the cutover change. Check sign-in on `admin.smarter.dev` with
   Discord, GitHub and Google. The shared cookie lets the public site and
   admin host share the login.

## Cluster certificate

`k8s/certificate.yaml` defines `admin-smarter-dev-cert` (secret
`admin-smarter-dev-tls`, `admin.smarter.dev` only, `letsencrypt-production`
HTTP-01). The ingress has no `cert-manager.io/cluster-issuer` annotation, so the
ingress-shim does not manage it. The old shim-made `smarter-dev-website-cert`
named `smarter.dev`, whose HTTP-01 challenge now lands on Cloudflare and would
fail at renewal (about Dec 11 2026; expiry Jan 10 2027).

Order, enforced by `deploy.yaml`: apply `certificate.yaml`, `kubectl wait` until
Ready, only then apply `site.yaml`. Until that apply, the ingress still serves
the old secret, so `admin.smarter.dev` is never without a valid certificate. If
the wait times out the deploy stops before the ingress changes.

`kubectl apply` never deletes, so after the roll is verified clean up by hand:

```
kubectl -n smarter-dev delete certificate smarter-dev-website-cert
kubectl -n smarter-dev delete secret smarter-dev-website-cert
```

The old Certificate stays owned by the ingress but is no longer reconciled
(no annotation); it is harmless until deleted except for a failing renewal
around Dec 11. Do not delete it before the new ingress is serving. The cluster
runs cert-manager v1.21.2. As I read it, the ingress-shim only reconciles (and
so only prunes) ingresses that carry the issuer annotation, so expect the
Certificate to survive and the delete to be two steps (Certificate, then
secret). If it was pruned, the first delete reports NotFound; the secret stays
either way.

### Undoing the apex move

Sending `smarter.dev` back to the cluster (the site repo's
`docs/production-host.md` undo) is not a DNS-only change: the cluster has no
`smarter.dev` rule and no certificate naming it.

Do not undo by reverting this change. A revert points the ingress back at the
`smarter-dev-website-cert` secret, which is deleted in the cleanup above, so
`admin.smarter.dev` would also be without a valid certificate until a new one
is issued. Instead, add to it:

1. Point the apex DNS back at the cluster first. HTTP-01 for `smarter.dev`
   cannot succeed before that.
2. Add a second Certificate for `smarter.dev` with its own secret, and wait
   for it to be Ready.
3. Add the `smarter.dev` rule and a second TLS entry using that secret to the
   ingress in `k8s/site.yaml`.

Between steps 1 and 3 (a minute or two once DNS has moved) the apex is served
with the wrong certificate. `admin.smarter.dev` is unaffected throughout.

## URL ownership

Production `SITE_BASE_URL` points to `smarter.dev` for public privacy, terms,
chat-agent, signup confirmation and account billing URLs. `ADMIN_BASE_URL`
points to `admin.smarter.dev` for Python-owned bot configuration, signed
channel-config links and chat-error links. Search links (`/s/<token>`,
including the OpenSearch description), search previews (`/ai/search/<token>`)
and the Polar checkout success URL (`/sudo/...`) use `SITE_BASE_URL`, because
the Worker serves them. Once the Cloudflare site serves `smarter.dev`
(site PR 138), the Worker will redirect tokens it doesn't know to the admin
host. Both default to `http://localhost:8000` for local
development.

Public content literals intentionally stay on `smarter.dev`: canonical and
Open Graph URLs in the resource controllers, the marketing link in the signup
email, and public privacy, terms and chat-agent links. These identify the
public site after the Worker cutover. The notice keeps its public account
security link because Python serves it until cutover and the Worker afterwards.
Email addresses ending `@smarter.dev` are contact or sender addresses and are
unrelated to routing. Tests using a `smarter.dev` base explicitly exercise
public URLs or URL formatting.

## Rolling back

The `DISCORD_REDIRECT_URI` configmap key is gone, so a plain
`kubectl rollout undo` on the website, agent-worker or chat-child-worker lands
on a ReplicaSet that requires it and hangs in `CreateContainerConfigError`.
Roll back by reverting the follow-up PR and then the cutover PR (#276) in git,
in that order, or by `kubectl set image` to the older tag on the current pod
spec (the old code starts without the variable). Google sign-in only works on
the admin callback, so do not roll back past this change without re-adding the
`smarter.dev` callback there.
