# Snip Authentication & Security Architecture — Interview Study Guide

> **Project Phase:** Core Authentication, Authorization, Session Management, and Security Hardening  
> **Tech Stack:** Python 3.12, FastAPI, SQLAlchemy 2.0 (Async), PostgreSQL (Neon), Argon2id (`pwdlib`), Mailpit (SMTP)

---

## Table of Contents
1. [Phase Overview & System Goals](#1-phase-overview--system-goals)
2. [End-to-End Architectural Flows](#2-end-to-end-architectural-flows)
3. [Deep-Dive: Modules, Functions & Methods](#3-deep-dive-modules-functions--methods)
   - [`app/core/security.py`](#appcoresecuritypy)
   - [`app/modules/auth/models.py`](#appmodulesauthmodelspy)
   - [`app/modules/auth/dependencies.py`](#appmodulesauthdependenciespy)
   - [`app/modules/auth/service.py`](#appmodulesauthservicepy)
   - [`app/modules/auth/router.py`](#appmodulesauthrouterpy)
4. [Security Principles & Engineering Decisions (The "Why")](#4-security-principles--engineering-decisions-the-why)
5. [Sessions vs. JWTs: In-Depth Comparison](#5-sessions-vs-jwts-in-depth-comparison)
6. [Top Interview Questions & Model Answers](#6-top-interview-questions--model-answers)
7. [Implementation Blueprint: How Each Phase Task is Done](#7-implementation-blueprint-how-each-phase-task-is-done)


---

## 1. Phase Overview & System Goals

This phase implements a **production-grade, dual-mode authentication and identity system**:
1. **Interactive Web Client Flow**: Stateful server-side sessions backed by PostgreSQL, persisted in secure `HttpOnly` cookies, protected by per-session CSRF tokens against Cross-Site Request Forgery.
2. **Programmatic / API Client Flow**: Cryptographically secure API keys (`snip_<random>`) using standard `Authorization: Bearer <key>` or `X-API-Key` headers for CLI tools, background workers, and automation.
3. **Full Account Lifecycle**: Registration, email verification via clickable links, login, logout, "log out everywhere" (session revocation across all devices), forgot password with anti-enumeration protection, and password reset with automatic session invalidation.

---

## 2. End-to-End Architectural Flows

### A. Dual Authentication Resolution (`get_current_user`)

```mermaid
flowchart TD
    Req[Incoming HTTP Request] --> CheckHeader{Has Authorization or X-API-Key header?}
    
    CheckHeader -- Yes --> ExtractKey[Extract raw API Key]
    ExtractKey --> HashKey[Compute SHA-256 hash]
    HashKey --> QueryKey[Query api_keys table by key_hash]
    QueryKey --> KeyFound{Valid, not revoked, unexpired?}
    KeyFound -- No --> Err401Key[HTTP 401 Unauthorized]
    KeyFound -- Yes --> TouchKey[Update last_used_at timestamp]
    TouchKey --> ReturnUser1[Return Authenticated User]
    
    CheckHeader -- No --> CheckCookie{Has snip_session cookie?}
    CheckCookie -- No --> Err401NoAuth[HTTP 401: Not authenticated]
    CheckCookie -- Yes --> HashSession[Compute SHA-256 hash]
    HashSession --> QuerySession[Query sessions table by token_hash]
    QuerySession --> SessionValid{Exists & within 30d expiry & within 7d inactivity?}
    SessionValid -- No --> DeleteSession[Delete expired session row] --> Err401Sess[HTTP 401: Session expired]
    SessionValid -- Yes --> ThrottleTouch{last_seen_at > 5 min ago?}
    ThrottleTouch -- Yes --> UpdateLastSeen[Update last_seen_at = now]
    ThrottleTouch -- No --> SkipTouch[Skip last_seen write]
    UpdateLastSeen --> ReturnUser2[Return Authenticated User]
    SkipTouch --> ReturnUser2
```

### B. State-Changing Writes & Conditional CSRF Protection (`get_current_user_write`)

```mermaid
flowchart TD
    Req[Mutating Request: POST / PUT / DELETE] --> AuthCheck{Auth Method?}
    AuthCheck -- API Key --> DirectExec[Exempt from CSRF -> Execute Request]
    AuthCheck -- Session Cookie --> CheckCSRF{X-CSRF-Token header provided?}
    CheckCSRF -- No --> Err403Missing[HTTP 403: Missing CSRF token]
    CheckCSRF -- Yes --> VerifyHash{secrets.compare_digest hash == session.csrf_token_hash?}
    VerifyHash -- No --> Err403Invalid[HTTP 403: Invalid CSRF token]
    VerifyHash -- Yes --> ExecWrite[Execute State-Changing Request]
```

---

## 3. Deep-Dive: Modules, Functions & Methods

### `app/core/security.py`
The cryptographic foundation of the application.

* **`password_hasher = PasswordHash.recommended()`**:
  * Configures `pwdlib` to use **Argon2id** (the winner of the Password Hashing Competition).
  * Automatically generates unique cryptographically secure 16-byte random salts per password.
  * Formats stored hashes using the standard string format: `$argon2id$v=19$m=65536,t=3,p=4$...`
* **`hash_password(password: str) -> str`**:
  * Takes plaintext password; runs memory-hard Argon2id key derivation; outputs hash string.
* **`verify_password(password: str, password_hash: str) -> bool`**:
  * Extracts the embedded salt and parameters from `password_hash`, re-hashes the candidate password, and performs a **constant-time comparison** to prevent timing attacks.
* **`generate_token() -> str`**:
  * Calls `secrets.token_urlsafe(32)`.
  * Generates 32 bytes (256 bits) of cryptographic randomness from the OS entropy source (`/dev/urandom` or `CryptGenRandom`), base64url-encoded (~43 characters).
* **`hash_token(token: str) -> str`**:
  * Returns `hashlib.sha256(token.encode("utf-8")).hexdigest()`.
  * Computes a deterministic 64-character hexadecimal SHA-256 digest.

---

### `app/modules/auth/models.py`
SQLAlchemy 2.0 mapped entities defining the schema.

* **`Session` (`sessions` table)**:
  * `id`: Integer primary key.
  * `user_id`: Foreign key referencing `users.id` with `ondelete="CASCADE"`.
  * `token_hash`: `String(64)`, unique index. **Only the SHA-256 hash of the session token is stored.**
  * `csrf_token_hash`: `String(64)`, nullable. Stores the SHA-256 hash of the CSRF token paired with this session.
  * `last_seen_at`: `DateTime(timezone=True)`. Tracks activity to enforce sliding-window idle timeouts.
  * `expires_at`: `DateTime(timezone=True)`. Enforces absolute session expiration (30 days).
* **`APIKey` (`api_keys` table)**:
  * `id`: Integer primary key.
  * `user_id`: Foreign key referencing `users.id` (`CASCADE`).
  * `name`: User-facing label (e.g. `"GitHub Action Deployment"`).
  * `prefix`: `String(20)`. The non-sensitive leading characters of the key (e.g. `snip_aB12...`) displayed on dashboards so users can identify their keys.
  * `key_hash`: `String(64)`, unique index. SHA-256 hash of the raw API secret.
  * `last_used_at`: Timestamp updated whenever the key authenticates a request.
  * `revoked_at`: Timestamp set when the user revokes the key. If `not None`, key is immediately rejected.
  * `expires_at`: Optional expiry date.
* **`EmailToken` (`email_tokens` table)**:
  * `user_id`: Target user.
  * `token_hash`: SHA-256 hash of the emailed token.
  * `purpose`: Distinguishes token privileges (`"verify_email"` vs `"reset_password"`).
  * `expires_at`: 24 hours for email verification; 1 hour for password reset.
  * `used_at`: Timestamp populated on first use. Prevents replay attacks.

---

### `app/modules/auth/dependencies.py`
FastAPI dependency injection pipelines for authentication and authorization.

* **`extract_api_key(authorization, x_api_key) -> str | None`**:
  * Inspects `Authorization: Bearer <key>` and `X-API-Key: <key>`. Strips whitespace and scheme prefixes case-insensitively.
* **`authenticate_via_api_key(raw_key, session) -> User`**:
  * Hashes `raw_key` via SHA-256.
  * Queries `api_keys` table.
  * Rejects if not found (`401 Invalid API key.`).
  * Rejects if `revoked_at` is set (`401 API key has been revoked.`).
  * Rejects if `expires_at` is in the past (`401 API key has expired.`).
  * Touches `last_used_at = now()`.
  * Returns the associated `User`.
* **`authenticate_via_session(session_token, session) -> tuple[User, AuthSession]`**:
  * Hashes `session_token` via SHA-256.
  * Queries `sessions` table.
  * Checks **Dual Expiration**:
    1. *Absolute expiration* (30 days from creation): Session is deleted if expired.
    2. *Inactivity sliding window* (7 days since `last_seen_at`): Session is deleted if idle.
  * **Database Write Throttling**: Updates `last_seen_at` only if more than 5 minutes have elapsed since the last update. This reduces high-frequency DB writes by orders of magnitude under continuous traffic.
* **`get_current_user(...) -> User`**:
  * Polymorphic auth dependency. Checks for API key first; falls back to session cookie; returns 401 if neither is valid.
* **`require_csrf_token(...) -> AuthSession`**:
  * Validates `snip_session` cookie + `X-CSRF-Token` header.
  * Uses `secrets.compare_digest(hash_token(csrf_token), auth_session.csrf_token_hash)` to resist timing side-channel attacks.
* **`get_current_user_write(...) -> User`**:
  * Designed for mutating endpoints (POST, PUT, DELETE).
  * If the caller provides an API key: authenticated directly without CSRF checks.
  * If the caller authenticates via cookie: validates the CSRF token before allowing execution.

---

### `app/modules/auth/service.py`
Business logic independent of HTTP routing.

* **`signup(session, data) -> SignupResponse`**:
  * Normalizes email (`lower().strip()`).
  * Checks for collision (raises `EmailAlreadyRegisteredError`).
  * Hashes password with Argon2.
  * Creates `User` and `EmailToken` (`purpose="verify_email"`).
  * Constructs working link: `{base_url}/api/v1/auth/verify-email?token={raw_token}`.
  * Dispatches async email via SMTP to Mailpit.
* **`login(session, data) -> tuple[LoginResponse, str]`**:
  * Looks up user by normalized email.
  * Calls `verify_password()` with Argon2.
  * Uses **unified error response** for unknown email and wrong password to prevent email enumeration.
  * Generates two separate tokens: `raw_session_token` and `raw_csrf_token`.
  * Stores their SHA-256 hashes in `sessions`.
  * Returns `(LoginResponse(csrf_token=...), raw_session_token)`.
* **`verify_email(session, token) -> None`**:
  * Hashes token, finds matching `EmailToken` with `purpose="verify_email"`.
  * Checks `used_at is None` and `expires_at > now()`.
  * Updates `user.email_verified_at = now()` and `email_token.used_at = now()`.
* **`forgot_password(session, email_input) -> ForgotPasswordResponse`**:
  * **Never reveals user existence**: Always returns `"If an account with that email exists, a password reset link has been sent."`
  * If user exists: invalidates prior unused reset tokens; generates new token with 1-hour expiration; sends email with `{base_url}/api/v1/auth/reset-password?token={raw_token}`.
* **`reset_password(session, token, new_password) -> ResetPasswordResponse`**:
  * Validates reset token (hash, expiry, unused).
  * Hashes new password with Argon2id.
  * Marks token as `used_at = now()`.
  * **Security Critical**: Executes `DELETE FROM sessions WHERE user_id = user.id` to instantly terminate all active sessions across all devices.
* **`logout_everywhere(session, user_id) -> None`**:
  * Deletes all rows in `sessions` matching `user_id`. Takes effect immediately.
* **`create_api_key(session, user_id, name, expires_in_days) -> tuple[APIKey, str]`**:
  * Generates secret formatted as `snip_<random_token>`.
  * Extracts prefix (`raw_key[:12]`).
  * Hashes full key with SHA-256 for storage in `api_keys`.
  * Returns `(APIKey, raw_key)` — the raw key is returned **only once**.
* **`revoke_api_key(session, user_id, key_id) -> None`**:
  * Finds key belonging to user and stamps `revoked_at = now()`.

---

### `app/modules/auth/router.py`
HTTP boundary declaring endpoints, request/response models, and cookie semantics.

* **`POST /api/v1/auth/signup`**: Returns `201 Created`.
* **`POST /api/v1/auth/login`**: Sets `snip_session` cookie:
  * `httponly=True`: Inaccessible to `document.cookie` / XSS.
  * `samesite="lax"`: Blocks cross-site forgery on subrequests.
  * `secure=settings.base_url.startswith("https://")`: Encrypted over TLS in production; works on HTTP localhost.
  * `max_age=30 days`, `path="/"`.
* **`GET /api/v1/auth/me`**: Reads current user via cookie or API key.
* **`POST /api/v1/auth/logout`**: Single-session logout. Deletes DB session and calls `response.delete_cookie()`.
* **`POST /api/v1/auth/logout-everywhere`**: Deletes all user sessions and clears cookie. Requires CSRF if cookie-authenticated.
* **`GET /api/v1/auth/verify-email?token=...`**: Enables one-click verification when clicking links in Mailpit or browser.
* **`POST /api/v1/auth/verify-email`**: API-compatible verification taking JSON body.
* **`POST /api/v1/auth/forgot-password`**: Triggers reset email; returns uniform 200 message.
* **`GET /api/v1/auth/reset-password?token=...`**: Validates link structure for frontend/browser navigation.
* **`POST /api/v1/auth/reset-password`**: Resets password and terminates active sessions.
* **`POST /api/v1/auth/api-keys`**: Creates key (requires CSRF if cookie-auth). Returns raw key once.
* **`GET /api/v1/auth/api-keys`**: Lists active and revoked keys with metadata.
* **`DELETE /api/v1/auth/api-keys/{id}`**: Revokes key (requires CSRF if cookie-auth).

---

## 4. Security Principles & Engineering Decisions (The "Why")

### 1. Why Argon2id for Passwords, but SHA-256 for Tokens?
* **Passwords** have **low entropy** (humans pick short, predictable words). An attacker with a leaked database can guess billions of candidate passwords per second on GPUs. Argon2id requires large memory (64MB) and multi-threaded computation, making hardware acceleration cost-prohibitive.
* **Tokens and API Keys** have **high entropy** (256 bits of true randomness from `secrets.token_urlsafe(32)`). There are $2^{256}$ combinations — mathematically impossible to brute force. A fast hash like SHA-256 is ideal here: it introduces zero server latency while ensuring that if the database is leaked, an attacker cannot recover the raw tokens to impersonate users.

### 2. The Cookie Security Trio
| Flag | What it prevents | How it works |
| :--- | :--- | :--- |
| **`HttpOnly`** | **XSS Token Theft** | Prevents JavaScript (`document.cookie`) from reading the cookie. If an attacker injects malicious JS, they cannot exfiltrate your session token. |
| **`SameSite=Lax`** | **Cross-Site Request Forgery (CSRF)** | Withholds the cookie on cross-site requests (e.g., an external site making a background `fetch()` or `POST` form submit to your API). Only attaches on same-site or top-level navigational GET requests. |
| **`Secure`** | **Man-in-the-Middle (MITM) Sniffing** | Directs the browser to only transmit the cookie over TLS/HTTPS connections. Prevents cleartext interception on unencrypted Wi-Fi networks. |

### 3. Why API Keys Don't Need CSRF Tokens
* Browsers automatically attach cookies to requests targeting a domain without JavaScript intervention. This "ambient authority" is why CSRF attacks exist.
* In contrast, **API keys must be explicitly attached via headers** (`Authorization: Bearer` or `X-API-Key`) by custom JavaScript code. A third-party malicious website cannot force a victim's browser to send custom headers cross-origin without failing CORS preflight checks (`OPTIONS`).

### 4. Sliding-Window Expiration with DB Write Throttling
* Security requires kicking out inactive users (7-day idle limit) while allowing active users to stay logged in up to an absolute ceiling (30 days).
* Updating `last_seen_at` on *every single request* would create excessive database write IOPS.
* **Solution**: Only update `last_seen_at` if at least **5 minutes** have elapsed since the previous timestamp (`if auth_session.last_seen_at <= now - timedelta(minutes=5)`).

---

## 5. Sessions vs. JWTs: In-Depth Comparison

| Dimension | Stateful Server Sessions (Our Implementation) | Stateless JSON Web Tokens (JWT) |
| :--- | :--- | :--- |
| **Storage Location** | Hash stored in DB/Redis; raw token in `HttpOnly` cookie. | Entire payload cryptographically signed, stored on client (memory/localStorage). |
| **Verification Cost** | One index lookup per request (sub-millisecond in PostgreSQL/Redis). | Zero DB lookups; CPU cryptographic signature verification only. |
| **Revocation** | **Instant**. `DELETE FROM sessions WHERE id = :id` logs out the user immediately. | **Hard**. Token remains valid until `exp` expires unless a stateful blocklist is maintained (which negates the stateless benefit). |
| **Payload Size** | Minimal (~43 bytes token in cookie header). | Large (300–1000+ bytes headers, claims, signature sent on every HTTP call). |
| **Session Control** | Trivial to inspect active devices, enforce single-device login, or offer "log out everywhere". | Impossible without external state tracking. |
| **Data Freshness** | Always current (role/permission changes reflect on next query). | Stale data (token claims reflect user status at time of issuance). |

### When to pick each:
* **Pick Sessions (Snip)**: When building monoliths, typical web apps, or dashboards where **immediate revocation**, active device control, and strict security trump distributed scaling overhead.
* **Pick JWTs**: When building high-throughput microservices where a single central database lookup would create an architectural bottleneck, or when issuing short-lived (5-minute) delegated access tokens via OAuth2/OIDC.

---

## 6. Top Interview Questions & Model Answers

#### Q1: "Why did you store SHA-256 hashes of API keys and session tokens instead of plain strings?"
> *"Defense-in-depth against data breaches. If an attacker gains read-only access to our database via SQL injection or a snapshot leak, having raw session tokens or API keys would allow them to immediately impersonate all active users and service accounts. Storing only the SHA-256 hash means the database contains only one-way digests; without the raw secret that only the client holds, the stolen hashes are useless to an attacker."*

#### Q2: "How does your system prevent account enumeration on login and forgot-password?"
> *"For login, we verify credentials and return the exact same generic `401 Unauthorized: 'Invalid email or password.'` regardless of whether the email was not found or the password was incorrect. For forgot-password, we always return `200 OK: 'If an account with that email exists, a password reset link has been sent.'` even if no account exists with that email. This prevents malicious actors from probing our endpoints to compile a list of registered user emails."*

#### Q3: "Why did you implement both a 30-day absolute expiration and a 7-day inactivity sliding window?"
> *"They address different attack surfaces. The 7-day inactivity window protects against abandoned devices: if a user stops using a computer or phone, the session dies automatically. The 30-day absolute limit guarantees that even an actively used session must eventually re-authenticate, ensuring long-lived compromised session tokens cannot persist indefinitely."*

#### Q4: "Why does resetting a password invalidate all active sessions?"
> *"If a user initiates a password reset, it usually means either they forgot their credentials or their account was potentially compromised. If an unauthorized party had an active session on an attacker device, leaving that session alive after a password reset would allow the intruder to retain access. Invalidating all sessions (`DELETE FROM sessions WHERE user_id = :id`) ensures only the person who possesses the new password can log back in."*

#### Q5: "How does your `current_user` dependency handle both browser users and developer scripts?"
> *"It implements a fallback strategy. First, it inspects incoming HTTP headers for `Authorization: Bearer <key>` or `X-API-Key: <key>`. If present, it resolves the caller via API key verification without requiring cookies or CSRF tokens. If no API key header is present, it looks for the `snip_session` cookie and resolves the server-side session. This unified dependency allows our application to serve both interactive dashboard users and programmatic APIs with zero endpoint duplication."*

#### Q6: "How would this session architecture scale if Snip grew to 10 million daily active users?"
> *"In PostgreSQL, session lookup is an indexed B-tree point query on `token_hash`, which is already very fast. At large scale, we would offload the `sessions` table to **Redis** or a Key-Value cluster. Redis provides in-memory sub-millisecond lookups, native key TTLs (which eliminates the need for manual cleanup jobs of expired rows), and scales horizontally via clustering, freeing our relational database for relational domain data like short links and analytics."*

---

## 7. Implementation Blueprint: How Each Phase Task is Done

This section breaks down how each specific requirement and task is implemented across the codebase.

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                       TASK IMPLEMENTATION MAP                               │
├───────────────────────────────┬─────────────────────────────────────────────┤
│ Task                          │ Primary Location & Mechanism                │
├───────────────────────────────┼─────────────────────────────────────────────┤
│ 1. Mailpit in Docker          │ docker-compose.yml (ports 1025, 8025)       │
│ 2. Security Helpers in Core   │ app/core/security.py (Argon2, secrets, SHA) │
│ 3. Database Migrations        │ migrations/versions/ (Alembic asyncpg)      │
│ 4. Signup Flow                │ app/modules/auth/service.py & router.py     │
│ 5. Login / Logout Cookies     │ app/modules/auth/router.py (HttpOnly flags) │
│ 6. current_user & Verification│ app/modules/auth/dependencies.py            │
│ 7. CSRF Token Protection      │ app/modules/auth/dependencies.py            │
│ 8. Single-Use Email Tokens    │ app/modules/auth/service.py (used_at column)│
│ 9. Session Management         │ app/modules/auth/router.py (/sessions)      │
│ 10. API Key Management        │ app/modules/auth/service.py (snip_ prefix)  │
│ 11. Scalar Documentation      │ app/main.py (custom_openapi securitySchemes)│
│ 12. Automated Test Suite      │ tests/test_auth.py (8 comprehensive tests)  │
└───────────────────────────────┴─────────────────────────────────────────────┘
```

### Task 1: Add Mailpit to Docker Compose and Open Its Inbox
* **How it is done**:
  * In [`docker-compose.yml`](file:///c:/Users/unosc/Documents/snip/docker-compose.yml), the `mailpit` service runs `axllent/mailpit:latest`.
  * Port **1025** is exposed for SMTP: FastAPI connects synchronously via `smtplib.SMTP(settings.smtp_host, settings.smtp_port)` wrapped in `asyncio.to_thread` in [`app/core/email.py`](file:///c:/Users/unosc/Documents/snip/app/core/email.py).
  * Port **8025** is exposed for HTTP: Developers open `http://localhost:8025` in their browser to view delivered emails, inspect HTML/plain text, or call Mailpit's REST API (`/api/v1/messages`) to inspect captured emails programmatically.

### Task 2: Security Helpers in Core
* **How it is done** in [`app/core/security.py`](file:///c:/Users/unosc/Documents/snip/app/core/security.py):
  1. **Argon2id Password Hashing**: Built using `pwdlib`'s `PasswordHash.recommended()`. `hash_password(password)` runs the memory-hard Argon2id key derivation function with an auto-generated 16-byte random salt. `verify_password(password, hash)` verifies the password in constant time.
  2. **Secure Random Tokens**: `generate_token()` calls Python's standard `secrets.token_urlsafe(32)`, which sources 256 bits of cryptographic entropy directly from the OS random device.
  3. **Fast Token Hashing**: `hash_token(token)` returns `hashlib.sha256(token.encode("utf-8")).hexdigest()`. High-entropy tokens don't need slow hashing; SHA-256 prevents plaintext token leaks if the database is dumped.

### Task 3: Migration for Users & Three Auth Tables
* **How it is done** in [`migrations/versions/`](file:///c:/Users/unosc/Documents/snip/migrations/versions/):
  * Alembic migration scripts define 4 interconnected tables in PostgreSQL:
    1. `users`: Stores user identity, `password_hash`, `email_verified_at`, and timestamps.
    2. `sessions`: Stores `user_id` (cascading foreign key), `token_hash` (unique index), `csrf_token_hash`, `device`, `ip_address`, `last_seen_at`, and `expires_at`.
    3. `api_keys`: Stores `user_id` (cascade), `name`, `key_hash` (unique index), `prefix` (first 12 chars), `last_used_at`, `expires_at`, and `revoked_at`.
    4. `email_tokens`: Stores `user_id` (cascade), `token_hash` (unique index), `purpose` (`verify_email` or `reset_password`), `expires_at`, and `used_at`.

### Task 4: Signup Flow
* **How it is done** in [`app/modules/auth/service.py:signup`](file:///c:/Users/unosc/Documents/snip/app/modules/auth/service.py#L58):
  1. Validates input with Pydantic: `email: EmailStr`, `password: str = Field(min_length=10, max_length=128)`.
  2. Normalizes email to lowercase with leading/trailing whitespace removed (`str(data.email).strip().lower()`).
  3. Checks if email already exists in `users`: if found, raises `EmailAlreadyRegisteredError` which maps to `HTTP 409 Conflict`.
  4. Hashes password using Argon2id (`hash_password`).
  5. Inserts new user record; creates an `EmailToken` with `purpose="verify_email"` expiring in 24 hours.
  6. Dispatches email via Mailpit containing a clickable verification link (`{base_url}/api/v1/auth/verify-email?token={token}`) and plain text token.

### Task 5: Login / Logout with Cookie Flags
* **How it is done** in [`app/modules/auth/router.py`](file:///c:/Users/unosc/Documents/snip/app/modules/auth/router.py):
  1. **Anti-Enumeration Error**: If the user is not found or `verify_password` returns `False`, returns identical `HTTP 401 Unauthorized: "Invalid email or password."`.
  2. **Fresh Session Generation**: On every successful login, generates a new random session token and a separate random CSRF token.
  3. **Cookie Configuration**: Attaches the raw session token via `response.set_cookie()`:
     * `key="snip_session"`
     * `httponly=True` (JavaScript cannot read `document.cookie`)
     * `samesite="lax"` (browser will not send cookie on cross-site subrequests)
     * `secure=settings.base_url.startswith("https://")` (true in HTTPS production, false in local dev)
     * `max_age=30 days`, `path="/"`.
  4. **Logout**: Deletes the active session from PostgreSQL immediately and clears the cookie via `response.delete_cookie()`.

### Task 6: The `current_user` Dependency & `require_verified`
* **How it is done** in [`app/modules/auth/dependencies.py`](file:///c:/Users/unosc/Documents/snip/app/modules/auth/dependencies.py):
  1. **Priority Order**: Inspects the incoming request for `Cookie: snip_session=...` first. If present, validates session. If no cookie is present, falls back to `X-API-Key` or `Authorization: Bearer <key>`.
  2. **Dual Expiration**:
     * Absolute 30-day limit: `auth_session.expires_at <= now` -> deletes session row, raises 401.
     * Sliding 7-day inactivity window: `auth_session.last_seen_at <= now - timedelta(days=7)` -> deletes session row, raises 401.
  3. **Throttled DB Writes**: Updates `last_seen_at = now` only if at least 5 minutes have elapsed since the previous timestamp (`last_seen_at <= now - timedelta(minutes=5)`).
  4. **`require_verified`**: A dependency layer built on top of `get_current_user`:
     ```python
     async def require_verified(current_user: User = Depends(get_current_user)) -> User:
         if current_user.email_verified_at is None:
             raise HTTPException(status_code=403, detail="Email address must be verified.")
         return current_user
     ```

### Task 7: CSRF Token Architecture
* **How it is done**:
  1. **Issuance**: On `POST /login`, a random CSRF token is returned in the response JSON body (`LoginResponse.csrf_token`), while its SHA-256 hash is saved in `sessions.csrf_token_hash`.
  2. **Enforcement on Writes**: All state-changing write operations (`POST`, `PUT`, `PATCH`, `DELETE`) authenticated by cookie require the `X-CSRF-Token` header.
  3. **Constant-Time Verification**: `secrets.compare_digest(hash_token(csrf_token), auth_session.csrf_token_hash)` checks the token. Missing or invalid tokens return `HTTP 403 Forbidden`.
  4. **API Key Exemption**: Requests authenticated via `X-API-Key` or `Authorization: Bearer` bypass CSRF checks because browsers do not attach custom auth headers to cross-origin requests.

### Task 8: Single-Use Expiring Email Tokens
* **How it is done** in [`app/modules/auth/service.py`](file:///c:/Users/unosc/Documents/snip/app/modules/auth/service.py):
  1. Tokens are 32 random bytes, saved only as SHA-256 hashes in `email_tokens`.
  2. **Verification tokens** expire in 24 hours; **Reset tokens** expire in 1 hour.
  3. **Replay Prevention**: Upon successful consumption, `token.used_at = datetime.now(UTC)` is recorded. Any request presenting an already-used token is rejected with `HTTP 400 Bad Request`.
  4. **Password Reset Revocation**: When `reset_password()` succeeds, it executes:
     ```python
     await session.execute(delete(AuthSession).where(AuthSession.user_id == user.id))
     ```
     This immediately logs the user out on all browsers and devices.

### Task 9: Session Management
* **How it is done** in [`app/modules/auth/router.py`](file:///c:/Users/unosc/Documents/snip/app/modules/auth/router.py):
  1. **List My Sessions** (`GET /api/v1/auth/sessions`): Queries active sessions for `current_user.id` where `expires_at > now` and `last_seen_at > now - 7 days`. Returns list of `SessionResponse` with IDs, device metadata, IP address, and timestamps.
  2. **Revoke One Session** (`DELETE /api/v1/auth/sessions/{id}`): Deletes a specific session row by ID provided it belongs to `current_user.id`. Takes effect immediately (the targeted browser receives 401 on its next call).
  3. **Log Out Everywhere** (`POST /api/v1/auth/logout-everywhere`): Deletes all session records for `current_user.id` in a single query and clears the calling browser's cookie.

### Task 10: API Keys Management
* **How it is done**:
  1. **Creation** (`POST /api/v1/auth/api-keys`): User submits a friendly name and optional expiry. The server generates `snip_<random_token>`.
  2. **Storage**: The server extracts `raw_key[:12]` as `prefix`, computes `hash_token(raw_key)`, and stores both in `api_keys`.
  3. **Single Secret Exposure**: The raw key is returned in `APIKeyCreateResponse.key` and never shown again.
  4. **Listing** (`GET /api/v1/auth/api-keys`): Returns `prefix`, `name`, `last_used_at`, `expires_at`, and `revoked_at`. Neither the raw key nor its hash is ever revealed.
  5. **Revocation** (`DELETE /api/v1/auth/api-keys/{id}`): Sets `revoked_at = datetime.now(UTC)`. Future requests using this key fail with `401 API key has been revoked.`.

### Task 11: Scalar & OpenAPI Auth Method Declaration
* **How it is done** in [`app/main.py`](file:///c:/Users/unosc/Documents/snip/app/main.py):
  * Overrides `app.openapi` with a custom callable that registers OpenAPI `securitySchemes`:
    ```python
    schema["components"]["securitySchemes"] = {
        "CookieAuth": {
            "type": "apiKey",
            "in": "cookie",
            "name": "snip_session",
            "description": "Stateful session cookie authentication",
        },
        "ApiKeyAuth": {
            "type": "apiKey",
            "in": "header",
            "name": "X-API-Key",
            "description": "API key authentication via X-API-Key or Authorization: Bearer header",
        },
    }
    schema["security"] = [{"CookieAuth": []}, {"ApiKeyAuth": []}]
    ```
  * When opening `/docs/scalar`, developers see both authentication schemes documented with interactive controls.

### Task 12: Automated Integration Test Suite
* **How it is done** in [`tests/test_auth.py`](file:///c:/Users/unosc/Documents/snip/tests/test_auth.py):
  * Uses `httpx.AsyncClient(transport=ASGITransport(app=app))` with `@pytest.mark.anyio`.
  * Includes 8 comprehensive async tests:
    1. `test_password_argon2`: Verifies Argon2id output prefix (`$argon2id$`) and rejection of invalid passwords.
    2. `test_signup_and_verify_email`: Tests signup, intercepts verification email, extracts link/token, verifies via GET link, and asserts token cannot be reused.
    3. `test_login_and_cookie_attributes`: Verifies identical 401 on bad password vs unknown email, checks CSRF token issuance, and asserts `HttpOnly`, `SameSite=lax`, and `Secure` cookie flags.
    4. `test_logout_and_logout_everywhere`: Tests immediate single-session deletion and "log out everywhere" terminating multiple concurrent clients.
    5. `test_forgot_and_reset_password`: Tests uniform message response, link delivery, password update with Argon2, and immediate revocation of old credentials.
    6. `test_api_keys_and_dual_auth`: Tests key generation, CSRF requirement on cookie writes, dual authentication (`Authorization: Bearer` and `X-API-Key`), and instant rejection upon revocation.
    7. `test_session_management`: Tests `GET /sessions` listing and selective deletion of a secondary session.
    8. `test_openapi_scalar_declares_auth_methods`: Verifies `CookieAuth` and `ApiKeyAuth` are declared in `/openapi.json`.


