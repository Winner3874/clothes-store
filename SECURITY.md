# Security and deployment notes

## Required deployment settings

Set `FLASK_SECRET_KEY` to a randomly generated secret. The application refuses to start without it. Keep `.env` out of Git. For a public HTTPS deployment, set `APP_ENV=production` and keep `SESSION_COOKIE_SECURE=true`.

Run behind a trusted HTTPS reverse proxy. Set `ECPAY_CALLBACK_BASE_URL` to the public HTTPS application URL. Do not use an ngrok free endpoint for production payments. Set `FLASK_DEBUG=1` only for local development.

Install dependencies from `requirements.txt` to enable Google sign-in verification.

## Database

The application currently uses SQLite and is intended for local development or a single application host with modest write traffic. SQLite write transactions are serialized; this project enables WAL and a 30-second busy timeout, and inventory changes use conditional updates inside write transactions. WAL improves reader/writer overlap but does not make SQLite a multi-writer database. Do not run multiple application hosts against a shared SQLite file. For multi-instance or sustained production traffic, migrate the database layer and existing data to PostgreSQL before scaling out; setting a PostgreSQL URL alone is not supported.

## Payment handling

Order totals and stock are calculated from the database in a write transaction. ECPay callbacks require a valid CheckMacValue, the configured merchant ID, a matching order number and amount, and a successful non-simulated result. LINE Pay confirmation uses the stored transaction ID and database total, then checks the returned order, transaction, and amount.

Only verified payment callbacks can move an order to paid. Sellers can move paid orders to shipped and shipped orders to delivered. A LINE Pay browser cancel return does not prove the provider cancelled the transaction, so it leaves the order and stock reservation pending. Check the provider before resolving a pending payment. There is no automated provider reconciliation or refund flow in this project.

## Request and account protections

State-changing browser requests are checked against the same-origin Origin or Referer header. Login attempts are limited per client IP. Login transitions reset the session, and cookies use HttpOnly and SameSite settings. Production mode enables Secure cookies and HSTS. Redirect targets are restricted to local URLs.

Google ID tokens are verified with the Google Auth library, including signature, audience, issuer, expiry, and nonce. Existing password accounts are not automatically linked by matching email.
