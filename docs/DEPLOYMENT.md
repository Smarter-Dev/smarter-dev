# Kubernetes Deployment Guide

This guide explains how to deploy the Smarter Dev application to a Kubernetes cluster with separate web and bot containers.

## Architecture

The application consists of two main services:
- **Web Service**: Skrift CMS (Litestar) web application — public site, `/api` bot API, and `/admin` interface
- **Bot Service**: Discord bot for community interaction

Both services share the same database and Redis instance but run as independent containers.

## Prerequisites

1. Kubernetes cluster (Digital Ocean recommended)
2. kubectl configured to access your cluster
3. Docker Hub account for container registry
4. Required secrets and credentials

## Required Secrets

Before deploying, you must create the following secrets in your cluster:

### 1. Create the secrets file

Copy the template and fill in your actual values:

```bash
cp k8s/secrets.template.yaml k8s/secrets.yaml
```

Edit `k8s/secrets.yaml` and replace ALL placeholder values with actual secrets:

- `database-url`: PostgreSQL connection string (the single application
  database; app tables live in its `skrift` schema)
- `redis-url`: Redis connection string
- `discord-bot-token`: Discord bot token from Discord Developer Portal
- `discord-application-id`: Discord application ID
- `discord-client-id`: Discord OAuth client ID (for admin interface)
- `discord-client-secret`: Discord OAuth client secret
- `api-secret-key`: Strong random string for API authentication
- `web-session-secret`: Strong random string for web sessions
- `bot-api-key`: Skrift-native `sk_` service key the bot uses against `/api`
  (minted per docs/v2/legacy-sunset/runbooks/01-rotate-bot-key.md)
- `typesafe-api-key`: TypeSafe API key for the default Jev proactive watcher

A separate `smarter-dev-migrate-secrets` secret holds the admin
(`doadmin`) `database-url` used only by the migrate job.

### 2. Apply secrets to cluster

```bash
kubectl apply -f k8s/secrets.yaml
```

**⚠️ Important**: Never commit `k8s/secrets.yaml` to version control. It contains sensitive credentials.

## Database Setup

The application requires PostgreSQL and Redis. You can use:

### Option 1: Managed Services (Recommended for Production)
- Digital Ocean Managed PostgreSQL
- Digital Ocean Managed Redis
- Update connection strings in secrets accordingly

### Option 2: In-Cluster Services
Deploy PostgreSQL and Redis to your cluster (not covered in this guide).

## GitHub Actions Setup

The CI/CD pipeline requires these GitHub Secrets:

1. **DIGITALOCEAN_ACCESS_TOKEN**: DigitalOcean API token
2. **DOCKER_USERNAME**: Docker Hub username
3. **DOCKER_PASSWORD**: Docker Hub password or access token

Configure these in your GitHub repository settings under Secrets and Variables.

### Automatic deployment on push to `main`

Every push to `main` triggers `.github/workflows/deploy.yaml`, which deploys
**both** services — there is no separate manual step for the bot:

1. Builds `smarter-dev-website` and `smarter-dev-bot` images, each tagged with
   the 7-char commit SHA.
2. Pushes both images to Docker Hub.
3. Applies `k8s/migrate-job.yaml`, which runs
   `scripts/migrate.py --only main` (this project's alembic tree against the
   single database; Skrift-core migrations are run manually on Skrift
   upgrades) and blocks the rollout on failure.
4. Runs `kubectl apply` on `k8s/deploy.yaml` (web) and `k8s/deploy-bot.yaml`
   (bot). Because the image tag in each manifest changes on every commit, the
   pod template changes, so Kubernetes performs a **rolling restart of both the
   web and the bot Deployments**.
5. Blocks on `kubectl rollout status` for both `deployment/smarter-dev-website`
   and `deployment/smarter-dev-bot`.

**The bot is restarted automatically by a push to `main` in production.** Manual
restarts (`pkill`/re-run) are only needed in *local* development, where the bot
process does not watch for file changes the way the web server does.

## Manual Deployment

If deploying manually without GitHub Actions:

### 1. Build and push containers

```bash
# Get commit SHA for tagging
TAG=$(git rev-parse --short HEAD)

# Build containers
docker build -f Dockerfile.web -t zzmmrmn/smarter-dev-website:$TAG .
docker build -f Dockerfile.bot -t zzmmrmn/smarter-dev-bot:$TAG .

# Push to registry
docker push zzmmrmn/smarter-dev-website:$TAG
docker push zzmmrmn/smarter-dev-bot:$TAG
```

### 2. Update deployment files

```bash
# Update image tags in deployment files
sed -i 's|<IMAGE_VERSION>|'${TAG}'|' k8s/deploy.yaml
sed -i 's|<IMAGE_VERSION>|'${TAG}'|' k8s/deploy-bot.yaml
```

### 3. Deploy to cluster

```bash
# Create namespace
kubectl apply -f k8s/namespace.yaml

# Apply configuration
kubectl apply -f k8s/configmap.yaml
kubectl apply -f k8s/secrets.yaml  # Make sure this exists and is configured

# Deploy services
kubectl apply -f k8s/deploy.yaml
kubectl apply -f k8s/deploy-bot.yaml
kubectl apply -f k8s/certificate.yaml
kubectl -n smarter-dev wait --for=condition=Ready certificate/admin-smarter-dev-cert --timeout=300s
kubectl apply -f k8s/site.yaml

# Verify deployment
kubectl rollout status deployment/smarter-dev-website
kubectl rollout status deployment/smarter-dev-bot
```

## Monitoring and Troubleshooting

### Check pod status
```bash
kubectl get pods -n smarter-dev
```

### View logs
```bash
# Web service logs
kubectl logs -f deployment/smarter-dev-website -n smarter-dev

# Bot service logs
kubectl logs -f deployment/smarter-dev-bot -n smarter-dev
```

### Health checks
The web service exposes a health endpoint at `/api/health` that Kubernetes uses for health checks.

The bot service uses process-based health checks since it doesn't expose HTTP endpoints.

## Scaling

### Web Service
Can be scaled horizontally:
```bash
kubectl scale deployment smarter-dev-website --replicas=3 -n smarter-dev
```

### Bot Service
Should remain at 1 replica to avoid Discord API conflicts:
```bash
# Keep at 1 replica
kubectl scale deployment smarter-dev-bot --replicas=1 -n smarter-dev
```

## Environment Variables

All configuration is handled through environment variables defined in:
- `k8s/configmap.yaml`: Non-sensitive configuration
- `k8s/secrets.yaml`: Sensitive credentials

The application uses Pydantic Settings to automatically load these from the environment.

### Proactive watcher

The bot deployment reads `typesafe-api-key` from `smarter-dev-secrets` as
`TYPESAFE_API_KEY`. The production ConfigMap selects pinned
`typesafe:jev-1.16.0`. Jev evaluates at most ten new messages with the last
15 prior messages, after five minutes of quiet or ten minutes from the first
pending message. Direct mentions and replies wake the agent immediately.
The separately configured GLM skim model remains available for text generation
after a wake; it does not classify messages when Jev fails. A Jev provider
error or timeout produces a logged abstention with no watcher wake or GLM call.
The evaluated Jev minimum-field confidence threshold is 0.0. That threshold
and the batch sizes were scored on `jev-1.13.0` and carried unchanged to
`jev-1.16.0`.

To roll back immediately, set `PROACTIVE_WATCHER_MODEL` on the bot Deployment
to `z-ai/glm-5.3-flash` with `kubectl set env deployment/smarter-dev-bot
PROACTIVE_WATCHER_MODEL=z-ai/glm-5.3-flash -n smarter-dev`, then verify its
rollout. Restore the same value in `k8s/configmap.yaml` before the next
GitHub Actions deployment so the rollback persists. That selection also
restores the former active/passive watcher schedule.

## Security Considerations

1. **Never commit secrets**: Keep `k8s/secrets.yaml` out of version control
2. **Use strong passwords**: Generate random strings for API keys and sessions
3. **Limit permissions**: Use service accounts with minimal required permissions
4. **Network policies**: Consider implementing network policies to restrict pod communication
5. **Resource limits**: Set appropriate CPU and memory limits to prevent resource exhaustion

## Troubleshooting Common Issues

### Bot not connecting to Discord
- Verify `DISCORD_BOT_TOKEN` is correct
- Check bot has necessary permissions in Discord server
- Ensure `DISCORD_APPLICATION_ID` matches your Discord application

### Database connection errors
- Verify `DATABASE_URL` format and credentials
- Check network connectivity to database
- Ensure database exists and is accessible

### Admin interface not working
- Check `DISCORD_CLIENT_ID` and `DISCORD_CLIENT_SECRET`
- Verify the callback URIs (`<admin host>/auth/<provider>/callback`) match your OAuth app settings
- The admin lives at `/admin` (Skrift's built-in interface); access requires
  a user with the administrator role
