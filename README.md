# HireADesi — backend API

This repository provides the FastAPI service for [hireadesi.com](https://hireadesi.com/) and [admin.hireadesi.com](https://admin.hireadesi.com/). It handles authentication, job search and posting, recruitment, resumes, messaging, site content, access controls, payments and wallets.

The production API base is `https://34-234-19-9.sslip.io/api/v1`. The December 2026 deployment runs Uvicorn behind Caddy on AWS EC2 in `us-east-1`, with MongoDB Atlas for persistence.

## Local development

Use Python 3.12, matching the [Dockerfile](Dockerfile). From the repository root, set up a virtual environment and install the pinned dependencies.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

For a fresh checkout, edit `.env` before starting the service. Use a development database, a unique JWT signing key and local admin credentials. The [settings module](app/core/config.py) defines the full configuration. The table lists the settings most relevant to local development.

| Area | Settings |
| --- | --- |
| Service | `ENVIRONMENT=development`, `API_PUBLIC_URL=http://localhost:8000`, `FRONTEND_URL=http://localhost:3000`, `ADMIN_URL=http://localhost:3001` |
| Database | `MONGODB_URI` and a separate `DATABASE_NAME` for development |
| Authentication | `SECRET_KEY`, `SUPER_ADMIN_EMAIL`, `SUPER_ADMIN_DEFAULT_PASSWORD`, `FIREBASE_PROJECT_ID`, `FIREBASE_SERVICE_ACCOUNT_JSON` |
| AI and media | `GROQ_API_KEY`, `GROQ_MODEL`, optional `XAI_API_KEY` and `XAI_MODEL`, Cloudinary settings, `UPLOAD_DIR`, `MAX_UPLOAD_SIZE_MB` |
| Email and payments | `RESEND_API_KEY`, `RESEND_FROM_EMAIL`, Stripe test keys and `STRIPE_WEBHOOK_SECRET` |
| Background tasks | `ENABLE_DIGEST_SCHEDULER=false` for local work without scheduled email delivery |

```sh
python -m uvicorn app.main:app --reload --port 8000
curl http://localhost:8000/health
```

Run the health check in a second terminal. The [health route](app/routers/health.py) reports service metadata. Development exposes [Swagger UI](http://localhost:8000/docs), [ReDoc](http://localhost:8000/redoc) and [OpenAPI](http://localhost:8000/openapi.json). Production disables those three endpoints.

For the [public frontend](https://github.com/ulmind-com/desi-job-frontend) and [admin console](https://github.com/ulmind-com/Desi-Job-Aadmin), set `NEXT_PUBLIC_API_URL=http://localhost:8000/api/v1` in each app's local environment. Both clients otherwise default to the production API.

## API guide

The [application entry point](app/main.py) mounts the following routes under `/api/v1`. The health check is at the origin root. Protected routes use bearer tokens and role checks.

| Area | Representative routes | Source |
| --- | --- | --- |
| Accounts | `POST /auth/register`, `/auth/login`, `/auth/verify`, `/auth/switch-role`, `/auth/admin/login`, `/auth/admin/change-password` | [Auth](app/routers/auth.py) |
| Profiles | `GET /users/me`, `/users/me/profile-insights`, `/users/{user_id}/public-insights`, `POST /users/candidates/{candidate_id}/unlock` | [Users](app/routers/users.py) |
| Jobs | `GET /jobs`, `/jobs/filters`, `/jobs/my/jobs`, `/jobs/post-status`, `POST /jobs`, `/jobs/check-duplicate`, `/jobs/{job_id}/expire` | [Jobs](app/routers/jobs.py) |
| Applications | `POST /applications`, `GET /applications/my-applications`, `/applications/received`, `PATCH /applications/{id}/status`, `POST /applications/{id}/forward` | [Applications](app/routers/applications.py) |
| Resumes | `POST /resumes/process-image`, `/resumes/parse-text`, `/resumes`, `GET /resumes/{id}/download-pdf` | [Resumes](app/routers/resumes.py) |
| Site content | `GET /content/{section}`, `PUT /admin/content/{section}`, `GET /categories`, `PATCH /categories/{id}` | [Content](app/routers/content.py) and [categories](app/routers/categories.py) |
| Locations | `GET /locations/detect`, `/locations/cities`, `/locations/nearby-businesses` | [Locations](app/routers/locations.py) |
| Messaging | `GET /chat/conversations`, WebSockets `/chat/ws` and `/chat/admin/ws`, `GET /notifications`, `POST /contact` | [Chat](app/routers/chat.py) and [notifications](app/routers/notifications.py) |
| Billing | `GET /billing/quota`, `POST /billing/unlock-page`, `/billing/create-checkout-session`, `/billing/verify-session`, `/billing/webhook` | [Billing](app/routers/billing.py) |
| Wallet | `GET /wallet/me`, `/wallet/recipients`, `POST /wallet/transfer`, `/wallet/topup/checkout`, `/wallet/topup/verify`, `/wallet/pay-unlock` | [Wallet](app/routers/wallet.py) |
| Administration | `GET /admin/dashboard`, `/admin/traffic`, `/admin/payments`, `/admin/wallets`, `/admin/system-health`, `PUT /admin/security/policy`, `/admin/monetization-config` | [Admin](app/routers/admin.py) |
| Database tools | `GET /admin/db/overview`, `/admin/db/collections/{collection_name}`, `POST /admin/db/sync-all` | [Database explorer](app/routers/admin_db.py) |

## Runtime behavior

- **State and persistence** · The [application store](app/services/seed_service.py) loads working state into memory. MongoDB stores core and telemetry state in separate `app_state` documents named `primary` and `telemetry`. CMS overrides use `site_content`. The store supports local snapshots, schedules background writes and flushes pending changes on graceful shutdown.
- **Request handling** · Security policy checks precede the [gateway cache](app/core/cache_gateway.py). Eligible public GETs can return cached data or an ETag-based `304`. Authenticated job listings bypass the shared cache. Requests continuing to the API pass through rate limiting. The gateway cache and rate limiter are process-local.
- **Jobs and CMS** · Startup synchronizes categories into the CMS. Search accepts category names, IDs and slugs. Skill matches can influence ranking for signed-in seekers. The `post_job` section controls form options and duplicate checks. Admin edits invalidate affected caches. The December 31 changes disabled live duplicate checks by default and introduced a local score threshold for AI review.
- **Integrations** · [AI services](app/services/grok_service.py) use Groq for resume extraction and job duplicate analysis, with optional xAI image processing and local text parsing. [ReportLab](app/services/pdf_service.py) generates resume PDFs. Other integrations include Cloudinary, Resend, Stripe, Firebase and OpenStreetMap services.
- **Access and time** · [Quota rules](app/services/quota_service.py) govern free job views, contact access and chat limits. The [wallet service](app/services/wallet_service.py) maintains balances and transaction records. [Portal time](app/core/timezone_utils.py) defaults to `America/New_York`. Global geo restrictions and automatic bans default to off. Admin can change the saved policy and manage individual IP blocks.

## Deployment and operations

The [AWS deployment script](deploy/deploy_to_aws.py) provisions EC2 resources and installs Caddy and the `desijobs-backend` systemd service. The production Elastic IP is `34.234.19.9`. Check service status and recent logs on the instance.

```sh
systemctl status desijobs-backend
journalctl -u desijobs-backend -n 100 --no-pager
```

The [weekly digest scheduler](app/services/digest_service.py) runs in process when `ENABLE_DIGEST_SCHEDULER` is enabled. For external scheduling, disable the loop, configure `CRON_SECRET` and send `POST /api/v1/digest/cron-tick` with the `X-Cron-Secret` header.
