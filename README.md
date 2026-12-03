# FraudGuard ET - Digital Payment Fraud Detection and Verification

Flutter client and FastAPI backend for payment receipt verification and transaction risk review.

## Backend connection

The app connects automatically to the deployed Render API at
`https://fraudguard-et-1.onrender.com`. No device IP address, URL entry, or
local tunnel is required. Previously saved backend URLs are discarded.

---

## Run locally

### 1. Start the API
Python 3.10-3.13 is recommended. In PowerShell:

```powershell
cd backend
python -m pip install -r requirements.txt
# Start the server (host 0.0.0.0 is required for phone access)
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### 2. Run Flutter
From the project root:
```bash
flutter pub get
flutter run
```

**Note:** The Flutter app continues to use the deployed Render API when run
locally. Starting the local backend above does not change the app's endpoint.

## Implemented features
- **QR & Receipt Scanning**: Uses Google ML Kit to scan both QR codes and text from paper or screenshots.
- **Message Analyzer**: Detects scams in SMS/Telegram messages via text or camera scan.
- **Risk Scoring**: Rule-based scoring for transfers (SIM swap detection, velocity checks).
- **Multi-language**: Full support for English and Amharic.
- **Backend**: Connects to the deployed Render API automatically.

## Production Notes
- The app uses the HTTPS Render API; no device-specific network settings or
  local HTTP endpoint are needed.
- Disabling Impeller is recommended for older devices (like Samsung M-series) to prevent black screens.

## Deploy the backend to Render

1. Push this repository to GitHub and create a new **Blueprint** in Render from that repository.
2. Render will read `render.yaml` and create the FastAPI service, PostgreSQL database, and persistent upload disk.
3. During setup, enter the admin email(s) for `ADMIN_EMAILS`. If you host a browser-based client, set `CORS_ORIGINS` in the service environment to its exact origin(s); the Android app does not use CORS.
4. The app is configured for `https://fraudguard-et-1.onrender.com`; no phone
   or computer IP address needs to be added to Render.

Keep the generated `JWT_SECRET` private. The PostgreSQL database stores app records, and the mounted disk stores uploaded education media across service restarts and deploys.

### Password reset email

Configure these environment variables on the backend to enable password resets:

- `SMTP_HOST`: your email provider's SMTP server.
- `SMTP_PORT`: SMTP port (defaults to `587`).
- `SMTP_USERNAME` and `SMTP_PASSWORD`: SMTP credentials; set both or leave both empty.
- `SMTP_FROM_EMAIL`: verified sender address.
- `SMTP_STARTTLS`: must remain `true` so reset codes are sent over an encrypted connection.

For Brevo, use `SMTP_HOST=smtp-relay.brevo.com`, `SMTP_PORT=587`, and
`SMTP_STARTTLS=true`. Set `SMTP_USERNAME` to the SMTP login shown under Brevo's
SMTP settings (it may differ from your Brevo account email), and
`SMTP_PASSWORD` to a generated **SMTP key**, not an API key. Use a sender address
verified in Brevo for `SMTP_FROM_EMAIL`. If port 587 is blocked, Brevo supports
port 2525 with TLS.

The app sends an eight-digit, single-use code that expires after 15 minutes. Reset
requests are rate-limited per account. If SMTP is not configured, the reset
screen reports that the service is unavailable.

### Administrator API provider management

Administrators can select **API Providers** at the far right of the bottom
navigation bar to register, edit, activate/deactivate, test, and remove external
providers. The same screen includes separate bank branding and provider
configuration sections. Admins can add a bank name and logo to the animated
verification carousel without configuring an API provider. Receipt verification
only lists banks that have an enabled configuration and active provider. CBE,
Awash, Dashen, BOA, Wegagen, Hibret, Nib, and Zemen are preconfigured. Each is
initially assigned to **Cheki (Temporary Provider)** through the existing Cheki
verification integration. When an official bank API is available, register its
API settings and assign it to that bank without changing other banks.

Bank logos can be uploaded as PNG, JPEG, or WebP files up to 2 MB. They are
stored in the persistent uploads directory and shown in the receipt verification
screen. A bank must be assigned an active provider and enabled to appear there.

Credentials are encrypted in the backend database and are never returned to
the client. Configure
`PROVIDER_ENCRYPTION_KEY` on the backend with a Fernet key and keep it backed up;
changing or losing this key makes saved provider credentials unreadable. Generate
one with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.

Provider URLs must use HTTPS and resolve to public IP addresses. Map the response
status explicitly (for example `{"status":"data.status","amount":"data.amount","reference":"data.reference"}`);
an HTTP 200 alone never verifies a receipt. The connection test confirms endpoint
reachability and authentication only. A provider must also be activated by an
administrator before it appears in the receipt verification form. Verification
history is available in the provider page and is retained if a provider is deleted.

The backend creates the provider-assignment and bank-branding tables and adds
the required columns on startup. For a manual SQLite schema migration, apply
`backend/migrations/001_bank_provider_configuration.sql` once to the existing
database before starting the updated backend. The migration registers Cheki and
the eight bank defaults and creates a per-bank configuration audit history.
PostgreSQL deployments receive the same schema updates through the backend's
SQLAlchemy initialization, including the bank brand and logo tables; do not run
the SQLite-specific SQL file against PostgreSQL.

Cheki is temporary, not an official bank API. A decoded or parsed receipt, an
HTTP success, a timeout, or any unavailable/invalid response is never treated as
a confirmed payment. Only Cheki's explicit verification response can produce a
verified result; all outcomes and provider/bank details are saved to transaction
history.
