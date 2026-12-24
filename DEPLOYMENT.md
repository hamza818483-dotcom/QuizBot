# Deployment System — HF Space Sync

## Current setup

- **Bot host (only one)**: `hamza-02/QuizBot` (Hugging Face Space, Docker SDK)
  at `https://hamza-02-quizbot.hf.space`. There is no second/standby Space.
- **CF Worker** (`atlasquizbotpro`) forwards Telegram webhook traffic to this
  Space. Only this one host may serve live Telegram traffic — dual-webhook /
  dual-instance caused a past account ban, never run a second live instance.

## GitHub Actions auto-sync (`.github/workflows/sync-to-hf.yml`)

On every push to `main`, the workflow pushes the full repo to
`hamza-02/QuizBot`. Secrets live in the Space's own Secrets/Variables
(HF dashboard → Space → Settings); the secrets-sync step in the workflow is
currently paused (`if: false`) because of a Variables collision.

## Required GitHub repo secrets (Settings → Secrets and variables → Actions)

| Secret name | Purpose |
|---|---|
| `HF_TOKEN` | Write-access token for the `hamza-02` account, pushes to the Space |
| `SPACE_SECRETS_JSON` | JSON blob of bot env vars (only used if the paused secrets-sync step is re-enabled) |

## Why this exists

HF Spaces occasionally get stuck in a "Build Queued" state that never
progresses, even after Factory Rebuild — a known HF platform-side bug. The
automated sync keeps code deploys one push away with no manual steps.
