# Snip Links REST API Architecture — Interview Study Guide

> **Project Phase:** Phase 05: Links REST API & Public Redirection  
> **Tech Stack:** Python 3.12, FastAPI, SQLAlchemy 2.0 (Async), PostgreSQL (Neon), Pydantic v2, Import-Linter, Pytest + AnyIO  

---

## Table of Contents
1. [Phase Overview & Product Architecture](#1-phase-overview--product-architecture)
2. [End-to-End Architectural Flows](#2-end-to-end-architectural-flows)
   - [A. Link Creation Flow (POST /api/v1/links)](#a-link-creation-flow-post-apiv1links)
   - [B. Public Redirection Flow (GET /{code})](#b-public-redirection-flow-get-code)
   - [C. Link Retrieval, Mutation & Deletion Flow](#c-link-retrieval-mutation--deletion-flow)
3. [Deep-Dive: Modules, Methods & Data Structures](#3-deep-dive-modules-methods--data-structures)
   - [`app/core/errors.py`](#appcoreerrorspy)
   - [`app/modules/links/schemas.py`](#appmoduleslinksschemaspy)
   - [`app/modules/links/repository.py`](#appmoduleslinksrepositorypy)
   - [`app/modules/links/service.py`](#appmoduleslinksservicepy)
   - [`app/modules/links/router.py`](#appmoduleslinksrouterpy)
   - [`.importlinter` & Architectural Contracts](#importlinter--architectural-contracts)
4. [Critical Engineering & Design Decisions (The "Why")](#4-critical-engineering--design-decisions-the-why)
   - [1. 302 Found vs. 301 Moved Permanently](#1-302-found-vs-301-moved-permanently)
   - [2. IDOR Prevention & Anti-Enumeration (404 vs. 403)](#2-idor-prevention--anti-enumeration-404-vs-403)
   - [3. Code Generation & Collision Retry Loop](#3-code-generation--collision-retry-loop)
   - [4. Router Precedence Order in FastAPI](#4-router-precedence-order-in-fastapi)
   - [5. Cross-Module Boundaries & Loose Coupling](#5-cross-module-boundaries--loose-coupling)
   - [6. Uniform Error Envelope Schema](#6-uniform-error-envelope-schema)
5. [Top Interview Questions & Model Answers](#5-top-interview-questions--model-answers)
6. [Summary Checklist: Done When Criteria](#6-summary-checklist-done-when-criteria)

---

## 1. Phase Overview & Product Architecture

Phase 05 delivers the **core product value** of Snip:
1. **Authenticated Link Management**: Logged-in users can create, list, inspect, update, and delete shortened links. Creating links requires an active, verified email address.
2. **Public Redirection Engine**: Anyone on the internet can follow a short code (`https://snip.it/{code}`) and be redirected seamlessly to the target destination.
3. **Collision Resistance & Custom Aliases**: Users can let the system generate a secure random 7-character base62 code (over 3.5 trillion combinations) or specify their own human-readable vanity alias (3–32 characters).
4. **Architectural Cleanliness & Boundary Enforcement**: Links interacts with the authentication subsystem strictly through its public facade (`app.modules.auth`), never touching private models or repositories. Cross-module isolation is statically checked by `import-linter`.

---

## 2. End-to-End Architectural Flows

### A. Link Creation Flow (`POST /api/v1/links`)

```mermaid
flowchart TD
    Req[POST /api/v1/links] --> AuthCheck{Auth Method?}
    
    AuthCheck -- Session Cookie --> CSRFCheck{Valid X-CSRF-Token header?}
    CSRFCheck -- Missing/Invalid --> Err403CSRF[HTTP 403 Forbidden]
    CSRFCheck -- Valid --> VerifyCheck
    
    AuthCheck -- API Key / Bearer --> VerifyCheck{User Email Verified?}
    VerifyCheck -- Unverified --> Err403Verify[HTTP 403 Forbidden: Email verification required]
    VerifyCheck -- Verified --> ValidateBody[Pydantic Validation: URL & Alias format]
    
    ValidateBody -- Invalid URL/Alias --> Err422[HTTP 422 Validation Error]
    ValidateBody -- Valid --> AliasCheck{Custom Alias Given?}
    
    AliasCheck -- Yes --> CheckAliasTaken{Alias already exists in DB?}
    CheckAliasTaken -- Yes --> Err409[HTTP 409 Conflict: Alias already taken]
    CheckAliasTaken -- No --> InsertLink[Save Link to Database]
    
    AliasCheck -- No --> GenCode[Generate 7-char Base62 Code]
    GenCode --> CheckCollision{Code exists in DB?}
    CheckCollision -- Collision (up to 5 retries) --> GenCode
    CheckCollision -- Free Code --> InsertLink
    
    InsertLink --> Return201[HTTP 201 Created: LinkOut JSON]
```

---

### B. Public Redirection Flow (`GET /{code}`)

```mermaid
flowchart TD
    Req[GET /{code}] --> RouteMatch{Matches static route /health, /docs, /api?}
    RouteMatch -- Yes --> StaticRoute[Handle normal endpoint]
    RouteMatch -- No --> QueryDB[Query DB for code]
    
    QueryDB --> Exists{Link Found?}
    Exists -- No --> Err404[HTTP 404 Not Found]
    Exists -- Yes --> CheckExpiry{expires_at set and < now UTC?}
    
    CheckExpiry -- Expired --> Err410[HTTP 410 Gone: Link has expired]
    CheckExpiry -- Active --> Redirect[HTTP 302 Found: Location = target_url]
```

---

### C. Link Retrieval, Mutation & Deletion Flow

```mermaid
flowchart TD
    Req[GET / PATCH / DELETE /api/v1/links/{code}] --> Auth[Authenticate via Cookie or API Key]
    Auth --> FindUserLink[Query DB where code = :code AND owner_id = :user_id]
    
    FindUserLink --> CheckFound{Found?}
    CheckFound -- No (does not exist OR owned by another user) --> Ret404[HTTP 404 Not Found - Anti-Enumeration]
    
    CheckFound -- Yes --> Method{HTTP Method}
    Method -- GET --> Ret200[HTTP 200 OK: LinkOut JSON]
    Method -- PATCH --> CheckCSRF{Cookie Write: Valid CSRF?}
    CheckCSRF -- Valid --> ApplyUpdate[Update target_url or expires_at] --> Ret200Updated[HTTP 200 OK]
    Method -- DELETE --> CheckCSRF2{Cookie Write: Valid CSRF?}
    CheckCSRF2 -- Valid --> DeleteRow[Delete DB Row] --> Ret204[HTTP 204 No Content]
```

---

## 3. Deep-Dive: Modules, Methods & Data Structures

### `app/core/errors.py`
Standardizes error shapes across the entire application into a single, predictable JSON envelope:
```json
{
  "code": "NOT_FOUND",
  "message": "Resource not found",
  "detail": null
}
```
- **`AppException`**: Base domain exception holding `status_code`, `code` (e.g. `NOT_FOUND`, `CONFLICT`, `GONE`), `message`, and optional `detail`.
- **Specialized Subclasses**:
  - `NotFoundError`: HTTP 404, code `NOT_FOUND`
  - `ConflictError`: HTTP 409, code `CONFLICT`
  - `GoneError`: HTTP 410, code `GONE`
  - `ForbiddenError`: HTTP 403, code `FORBIDDEN`
  - `UnauthorizedError`: HTTP 401, code `UNAUTHORIZED`
- **Global Handlers (`install_error_handlers(app)`)**:
  - Catches `AppException` and maps directly to JSON.
  - Catches `StarletteHTTPException` (e.g., standard 404/405/500) and transforms it into the uniform envelope.
  - Catches FastAPI's `RequestValidationError` (HTTP 422) and shapes Pydantic schema validation failures into `{"code": "VALIDATION_ERROR", "message": "Validation failed", "detail": [...]}`.

---

### `app/modules/links/schemas.py`
Uses Pydantic v2 for strict boundary validation:
- **`LinkCreate`**:
  - `url: HttpUrl`: Must be a valid HTTP or HTTPS URI.
  - `alias: str | None`: Optional. Length 3 to 32 characters, regex `^[a-zA-Z0-9_-]+$`. Rejects whitespace and special characters.
  - `expires_at: datetime | None`: Optional expiration timestamp.
- **`LinkUpdate`**:
  - `url: HttpUrl | None = None`: Optional new target URL.
  - `expires_at: datetime | None = None`: Optional updated expiration timestamp.
- **`LinkOut`**:
  - Serializes response with `code`, `target_url`, `short_url` (derived using `settings.base_url`), `owner_id`, `expires_at`, `created_at`, `updated_at`.

---

### `app/modules/links/repository.py`
Encapsulates all database interactions using SQLAlchemy 2.0 async select/delete statements:
- **`get_link_by_code(db, code)`**: Looks up link strictly by code (used for public redirect).
- **`get_user_link_by_code(db, code, user_id)`**: Looks up link by `(code, owner_id)`. Essential for **authorization & anti-enumeration**.
- **`list_links_by_owner(db, user_id)`**: Fetches all links belonging to a given user, ordered newest first.
- **`create_link(db, code, target_url, owner_id, expires_at)`**: Adds and commits new `Link` instance.
- **`delete_link(db, link)`**: Removes the link from the database.

---

### `app/modules/links/service.py`
Contains business rules and domain logic:
- **`create_link(db, user, data)`**:
  - If `data.alias` is provided: checks if alias exists in DB. If taken, raises `ConflictError(code="CONFLICT", message=f"Alias '{alias}' is already taken.")`.
  - If no alias provided: executes a retry loop up to 5 times generating `generate_code(7)`. If no collision, proceeds.
  - Stores `str(data.url)` and commits. Returns `format_link_out(link)`.
- **`resolve_redirect(db, code)`**:
  - Fetches link by code. If none, raises `NotFoundError`.
  - Checks if `link.expires_at` is set and earlier than `datetime.now(UTC)`. If expired, raises `GoneError(code="GONE", message="This link has expired.")`.
  - Returns `link.target_url`.
- **`get_user_link(db, user, code)`**, **`update_user_link(db, user, code, data)`**, **`delete_user_link(db, user, code)`**:
  - Queries link by `(code, user.id)`. If missing or belonging to someone else, immediately raises `NotFoundError`.
  - Enforces that no foreign user can discover or mutate another user's links.

---

### `app/modules/links/router.py`
Defines FastAPI endpoints across two APIRouter instances:
1. **`router` (Prefix: `/api/v1/links`)**:
   - `POST /`: Dependency `require_verified_write` enforces that the user is logged in, their email is verified, and CSRF token is verified if using a cookie. Returns 201 Created.
   - `GET /`: Dependency `get_current_user` lists all links for the caller. Returns 200 OK.
   - `GET /{code}`: Dependency `get_current_user` returns single link details. Returns 200 OK.
   - `PATCH /{code}`: Dependency `get_current_user_write` validates CSRF for cookie sessions. Updates target URL or expiry. Returns 200 OK.
   - `DELETE /{code}`: Dependency `get_current_user_write` validates CSRF for cookie sessions. Deletes link. Returns 204 No Content.
2. **`redirect_router` (Root Level: `/{code}`)**:
   - Public route without auth requirements.
   - Calls `resolve_redirect(db, code)`.
   - Returns `RedirectResponse(url=target_url, status_code=status.HTTP_302_FOUND)`.

---

### `.importlinter` & Architectural Contracts
Enforces strict decoupling across domain modules in our modular monolith:
```ini
[importlinter:contract:1]
name = Forbid links from importing auth internals
type = forbidden
source_modules = app.modules.links
forbidden_modules =
    app.modules.auth.models
    app.modules.auth.repository
    app.modules.auth.service
allow_indirect_imports = true
```
- `links` can only import from `app.modules.auth` (its public interface: `get_current_user`, `require_verified_write`).
- It cannot access `auth.models`, `auth.service`, or `auth.repository`.
- `auth` is likewise forbidden from importing `links` internals.
- Direct coupling is prevented, making services independently refactorable or extractable into microservices in the future.

---

## 4. Critical Engineering & Design Decisions (The "Why")

### 1. 302 Found vs. 301 Moved Permanently
- **Why NOT 301?**  
  HTTP 301 indicates "Moved Permanently". Browsers and intermediate CDNs cache 301 redirects aggressively in local storage. Once cached, the browser will navigate directly to the target URL on subsequent visits without ever hitting the Snip server. This would completely blind our analytics, click counting, and expiration enforcement!
- **Why 302 Found?**  
  HTTP 302 indicates a temporary redirect. Browsers re-query the Snip server on every single click, ensuring 100% accurate click metrics and immediate revocation when a link expires or is deleted.

### 2. IDOR Prevention & Anti-Enumeration (404 vs. 403)
- If Alice requests `GET /api/v1/links/bob-secret-doc`, returning `403 Forbidden` would inform Alice that the code `bob-secret-doc` **does exist** in the system, leaking metadata and confirming sensitive vanity codes.
- By returning `404 Not Found`, the API behaves identically for non-existent links and links owned by other users. Alice cannot enumerate resources or discern between missing and private links.

### 3. Code Generation & Collision Retry Loop
- A 7-character base62 code yields $62^7 \approx 3.52 \times 10^{12}$ (over 3.5 trillion) unique combinations.
- With uniform distribution, the collision probability remains negligible even at tens of millions of records.
- To handle rare collisions safely without failing user requests, `create_link` uses a 5-attempt retry loop that re-generates random codes before aborting with a 500 error.

### 4. Router Precedence Order in FastAPI
- FastAPI evaluates routes in the exact order they are registered with `app.include_router()`.
- The public redirect route is registered on root with a parameter pattern: `/{code}`.
- If registered first, requests to `/health`, `/docs/scalar`, `/openapi.json`, or `/api/v1/*` could be treated as `{code}` parameters and looked up in the database!
- **Rule:** Specific routers (`auth_router`, `links_router`, `/health`, `/docs/scalar`) are registered **first**. The catch-all `redirect_router` (`/{code}`) is registered **last**.

### 5. Cross-Module Boundaries & Loose Coupling
- High coupling between modules turns monoliths into unmaintainable "big balls of mud".
- In Snip, modules expose public contracts via `__init__.py`.
- `app.modules.links` depends only on abstract dependencies (`get_current_user`, `require_verified_write`) exported by `app.modules.auth`.
- `import-linter` runs as an automated lint check in CI to immediately catch boundary leaks.

### 6. Uniform Error Envelope Schema
- Client applications (frontend SPA, mobile apps, third-party API clients) require consistent error parsing.
- Having some endpoints return `{"detail": "Not found"}` (FastAPI default) and others return `{"error": "message"}` forces clients to implement fragile multi-format parsing.
- Our centralized error handler interceptor guarantees that all 4xx and 5xx responses conform to `{"code": str, "message": str, "detail": ...}`.

---

## 5. Top Interview Questions & Model Answers

### Q1: "Why would you choose HTTP 302 over HTTP 301 for a URL shortener?"
> **Answer:**  
> "A 301 Moved Permanently response is heavily cached by client browsers and intermediate proxies. If we returned a 301, subsequent visits from that user would bypass our application entirely and go straight to the destination URL. In a URL shortening service, our core value proposition includes real-time click tracking, geolocation analytics, link expiration, and immediate link revocation. A 302 Found (or 307 Temporary Redirect) forces the client browser to make a fresh request to our backend every time, allowing us to record analytics and verify that the link has not expired or been deleted."

---

### Q2: "How do you protect against Insecure Direct Object References (IDOR) on link management endpoints?"
> **Answer:**  
> "IDOR occurs when an endpoint accepts a resource identifier (like `/api/v1/links/{code}`) and fetches the record without validating whether the requesting user owns that resource. In Snip, our repository methods (`get_user_link_by_code`) query on a composite condition: `WHERE code = :code AND owner_id = :user_id`. Furthermore, if the record is not found for that owner, we return a `404 Not Found` rather than a `403 Forbidden`. This not only blocks unauthorized reads and mutations, but also prevents attackers from enumerating which codes exist in the database."

---

### Q3: "How does your system handle database unique constraint collisions during high-concurrency link shortening?"
> **Answer:**  
> "We generate 7-character base62 codes using cryptographically secure randomness via Python's `secrets` module, which yields over 3.5 trillion possibilities. While collision probability is mathematically minute at moderate scales, our service layer implements a bounded retry loop (up to 5 attempts) that checks for collision and generates a new code before committing. For user-specified custom aliases, collision is treated as a deterministic conflict, returning an immediate `409 Conflict` so the client can choose an alternative."

---

### Q4: "How do you ensure that modular monolith boundaries don't degrade over time into spaghetti code?"
> **Answer:**  
> "We implement explicit architectural boundaries through contract linting with `import-linter`. Each business module (such as `auth`, `links`, `users`) defines its public facade in `__init__.py`. We configure lint contracts forbidding any module from directly importing internal models, repositories, or services of another module. We run this check both as an automated unit test in pytest and as a dedicated step in CI (`uv run lint-imports`). If an engineer introduces an unauthorized direct dependency, the build fails immediately."

---

### Q5: "Why must the public redirect router be mounted last in FastAPI?"
> **Answer:**  
> "FastAPI evaluates incoming request URLs against its route registry in sequential order of registration. Because the public redirect endpoint matches the root pattern `/{code}`, any single-segment URL matches this route unless a preceding route takes priority. If `redirect_router` were mounted first, requests to `/health`, `/docs`, or `/openapi.json` would be captured by `/{code}` and trigger database lookups, breaking system monitoring and OpenAPI documentation. Mounting `redirect_router` last ensures all specific operational and API paths are evaluated first."

---

## 6. Summary Checklist: Done When Criteria

| Requirement | Implementation Details | Verified Status |
| :--- | :--- | :---: |
| **All Endpoints in Scalar** | Registered `/api/v1/links` (CRUD) and `/{code}` redirect; visible in Scalar docs | **PASS** |
| **Dual Authentication** | Supports both session cookies (with CSRF) and API keys (`X-API-Key` / `Bearer`) | **PASS** |
| **Ownership Isolation** | Other users' links return 404 (never 403); no cross-user data leakage | **PASS** |
| **Redirect 302 & Expired 410** | Active link returns 302 Found; expired link returns 410 Gone; unknown 404 | **PASS** |
| **Uniform Error JSON** | All errors return uniform `{"code": ..., "message": ...}` schema via `core/errors.py` | **PASS** |
| **Import-Linter Enforcement** | 4 contracts kept, 0 broken; verified catching deliberate bad imports | **PASS** |
| **Automated Test Coverage** | 41/41 tests passing across `test_auth.py`, `test_links.py`, `test_security.py`, `test_codes.py`, `test_health.py` | **PASS** |

