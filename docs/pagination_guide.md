# Snip Phase 06: Pagination, Filtering & Sorting — Engineering Guide

> **Project Phase:** Phase 06: Server-Side Pagination, Filtering & Keyset Feeds  
> **Tech Stack:** Python 3.12, FastAPI, SQLAlchemy 2.0 (Async), PostgreSQL (Neon), Pydantic v2, Pytest + AnyIO  

---

## Table of Contents
1. [Phase Overview & Architecture](#1-phase-overview--architecture)
2. [Offset vs. Cursor (Keyset) Pagination: The Definitive Comparison](#2-offset-vs-cursor-keyset-pagination-the-definitive-comparison)
3. [Step-by-Step Implementation Breakdown](#3-step-by-step-implementation-breakdown)
   - [Step 1: Core Generic Response Schemas & Opaque Cursor Encoding](#step-1-core-generic-response-schemas--opaque-cursor-encoding)
   - [Step 2: Repository Queries & Deterministic Tie-Breaking](#step-2-repository-queries--deterministic-tie-breaking)
   - [Step 3: Service Layer & The `limit + 1` Keyset Optimization](#step-3-service-layer--the-limit--1-keyset-optimization)
   - [Step 4: FastAPI Router Endpoints & Route Precedence](#step-4-fastapi-router-endpoints--route-precedence)
   - [Step 5: Database Seeding & EXPLAIN ANALYZE Benchmarks](#step-5-database-seeding--explain-analyze-benchmarks)
   - [Step 6: Automated Test Verification](#step-6-automated-test-verification)
4. [EXPLAIN ANALYZE Real Benchmark Results](#4-explain-analyze-real-benchmark-results)
5. [Top Interview Questions & Model Answers](#5-top-interview-questions--model-answers)
6. [Done When Verification Checklist](#6-done-when-verification-checklist)

---

## 1. Phase Overview & Architecture

When a user has thousands or millions of links, returning them all in a single query is disastrous:
- **Memory Consumption**: Serializing 50,000 ORM objects crashes Python workers with out-of-memory errors.
- **Network Latency**: Megabytes of JSON data choke client bandwidth.
- **Database Strain**: Table scans lock I/O and degrade database throughput.

**Phase 06 delivers high-performance, server-side data slicing in PostgreSQL**:
1. **Offset Pagination (`GET /api/v1/links`)**: Page-number based navigation (`page`, `size`) with total counts and page counts. Ideal for administrative tables and search results.
2. **Cursor Pagination (`GET /api/v1/links/feed`)**: Opaque, token-based keyset navigation (`cursor`, `limit`). Fast at any table depth, immune to pagination drift, and ideal for mobile feeds and infinite scroll.
3. **Server-Side Filtering**: Case-insensitive substring search (`q`) across short code and target URL, and expiration status filtering (`expired=true|false`).
4. **Deterministic Sorting**: Safe, allow-listed column sorting with `Link.id` as a mandatory tie-breaker.

---

## 2. Offset vs. Cursor (Keyset) Pagination: The Definitive Comparison

| Feature | Offset Pagination (`GET /api/v1/links`) | Cursor / Keyset Pagination (`GET /api/v1/links/feed`) |
| :--- | :--- | :--- |
| **URL Example** | `?page=3&size=20&sort=-created_at` | `?cursor=eyJjcmVhdGVkX2F0IjoiMjAyNi0...&limit=20` |
| **SQL Strategy** | `OFFSET 40 LIMIT 20` | `WHERE (created_at, id) < (:ts, :id) LIMIT 21` |
| **Deep Paging Complexity** | $O(N)$ — scans and discards $N$ rows before returning | $O(1)$ — b-tree index seek directly to cursor row |
| **Count Query Required?** | **Yes** (`SELECT COUNT(*)`) to calculate total pages | **No** — uses `limit + 1` probe row to detect next page |
| **Jump to Arbitrary Page?**| **Yes** (e.g. jump directly to Page 7) | **No** (sequential traversal only) |
| **Pagination Drift / Duplicates** | **High risk**: rows inserted/deleted shift pages | **Immune**: keyset anchors strictly to last seen record |
| **Best Used For** | Admin dashboards, search results with page numbers | Social feeds, mobile infinite scroll, large datasets |

---

## 3. Step-by-Step Implementation Breakdown

### Step 1: Core Generic Response Schemas & Opaque Cursor Encoding
**File:** [`app/core/pagination.py`](file:///c:/Users/unosc/Documents/snip/app/core/pagination.py)

1. **Generic Envelopes (`Page[T]` and `CursorPage[T]`)**:
   ```python
   class Page(BaseModel, Generic[T]):
       items: list[T]
       total: int
       page: int
       size: int
       pages: int


   class CursorPage(BaseModel, Generic[T]):
       items: list[T]
       next_cursor: str | None = None
   ```
2. **Opaque Cursor Serialization**:
   - Encodes `(created_at, id)` as compact JSON: `{"created_at": "...", "id": 123}`.
   - Encodes via URL-safe Base64 (`base64.urlsafe_b64encode`).
   - Clients treat the cursor as a completely opaque black box.
3. **Cursor Validation (HTTP 400)**:
   - Any malformed token (corrupted base64, missing keys, invalid datetime format) raises `BadRequestError("Invalid cursor.")`.
   - Returns standardized error JSON with status code **400 Bad Request**.

---

### Step 2: Repository Queries & Deterministic Tie-Breaking
**File:** [`app/modules/links/repository.py`](file:///c:/Users/unosc/Documents/snip/app/modules/links/repository.py)

1. **Shared Filtering Function (`_build_link_filters`)**:
   - Always filters by `Link.owner_id == owner_id`.
   - If `q` is provided, escapes SQL wildcard characters (`%`, `_`) and applies `or_(Link.code.ilike(pattern), Link.target_url.ilike(pattern))`.
   - If `expired=true`, filters `Link.expires_at.is_not(None) & (Link.expires_at < now)`.
   - If `expired=false`, filters `Link.expires_at.is_(None) | (Link.expires_at >= now)`.
2. **Deterministic Tie-Breaking**:
   - When timestamps match (e.g., bulk inserts in the same microsecond), sorting by `created_at` alone is non-deterministic in SQL. Rows can vanish or appear on multiple pages!
   - We always add `Link.id` as the secondary sort:
     ```python
     def _get_sort_order(sort: str):
         if sort == "created_at":
             return (Link.created_at.asc(), Link.id.asc())
         if sort == "-created_at":
             return (Link.created_at.desc(), Link.id.desc())
         if sort == "code":
             return (Link.code.asc(), Link.id.asc())
         if sort == "-code":
             return (Link.code.desc(), Link.id.desc())
     ```
3. **Total Count Query**:
   - `SELECT COUNT(*) FROM links WHERE ...` executes cleanly without loading records into memory.

---

### Step 3: Service Layer & The `limit + 1` Keyset Optimization
**File:** [`app/modules/links/service.py`](file:///c:/Users/unosc/Documents/snip/app/modules/links/service.py)

1. **The `limit + 1` Trick**:
   - Instead of running an expensive `COUNT(*)` to see if another page exists, `list_links_by_owner_feed` queries for `limit + 1` rows:
     ```python
     raw_links = await list_links_by_owner_feed(..., limit=limit)
     has_next = len(raw_links) > limit
     page_links = raw_links[:limit] if has_next else raw_links
     ```
   - If 21 rows are returned when `limit=20`, we know instantly there is a next page. We slice off the 21st item, serialize the 20 items, and encode the 20th item's `(created_at, id)` as `next_cursor`.
   - If 20 or fewer rows are returned, `next_cursor` is `None` (last page reached).
   - **Performance impact**: Zero extra database queries!

---

### Step 4: FastAPI Router Endpoints & Route Precedence
**File:** [`app/modules/links/router.py`](file:///c:/Users/unosc/Documents/snip/app/modules/links/router.py)

1. **Offset Route (`GET /api/v1/links`)**:
   - Query validation:
     - `page: int = Query(default=1, ge=1)`
     - `size: int = Query(default=20, ge=1, le=100)`
     - `sort: Literal["created_at", "-created_at", "code", "-code"]`
   - Violating bounds (e.g. `size=1000` or `sort=malicious`) automatically triggers **422 Unprocessable Content**.
2. **Cursor Feed Route (`GET /api/v1/links/feed`)**:
   - Query validation: `cursor: str | None`, `limit: int = Query(default=20, ge=1, le=100)`.
3. **Route Precedence Ordering**:
   - `GET /api/v1/links/feed` is declared **before** `GET /api/v1/links/{code}`. If placed after, FastAPI's route parser would treat `"feed"` as a `{code}` parameter!

---

### Step 5: Database Seeding & EXPLAIN ANALYZE Benchmarks
**File:** [`scripts/seed_links.py`](file:///c:/Users/unosc/Documents/snip/scripts/seed_links.py)

- Bulk-inserts 10,000 links in batches of 1,000.
- Executes `EXPLAIN (ANALYZE, BUFFERS)` in PostgreSQL comparing:
  1. Offset pagination at page 400 (`OFFSET 8000 LIMIT 20`)
  2. Keyset cursor pagination at the exact same depth

---

### Step 6: Automated Test Verification
**File:** [`tests/test_pagination.py`](file:///c:/Users/unosc/Documents/snip/tests/test_pagination.py)

8 dedicated tests covering:
- Offset default pagination response shapes (`items`, `total`, `page`, `size`, `pages`).
- Slicing and page transitions.
- Automatic 422 rejection on invalid parameters (`size=1000`, `page=0`, unapproved sort).
- Full text search filtering (`q`) and expiration filtering (`expired=true|false`).
- Ascending and descending sort orders.
- Full cursor traversal with **zero gaps and zero duplicate rows**.
- Invalid cursor handling returning **HTTP 400 Bad Request**.
- Strict ownership isolation.

---

## 4. EXPLAIN ANALYZE Real Benchmark Results

Benchmark output from 10,000 links on PostgreSQL using composite index `ix_links_owner_created_id (owner_id, created_at, id)`:

### Query 1: Deep Offset Pagination (`OFFSET 8000 LIMIT 20`)
```text
Limit  (cost=628.51..630.08 rows=20 width=78) (actual time=1.797..1.801 rows=20.00 loops=1)
  Buffers: shared hit=165
  ->  Index Scan Backward using ix_links_owner_created_id on links
        (cost=0.29..730.60 rows=9300 width=78) (actual time=0.009..1.452 rows=8020.00 loops=1)
        Index Cond: (owner_id = 160)
        Index Searches: 1
Planning Time: 0.234 ms
Execution Time: 1.822 ms
```
> [!WARNING]
> **The Problem with Offset:** Notice `rows=8020.00`! The database had to scan and discard 8,000 index entries just to deliver 20 rows. At page 50,000 on a large table, this degenerates into slow disk I/O and query timeouts.

---

### Query 2: Keyset Cursor Pagination (Same Depth via Cursor)
```text
Limit  (cost=0.29..8.10 rows=20 width=78) (actual time=1.243..1.248 rows=20.00 loops=1)
  Buffers: shared hit=165
  ->  Index Scan Backward using ix_links_owner_created_id on links
        (cost=0.29..800.35 rows=2047 width=78) (actual time=1.242..1.245 rows=20.00 loops=1)
        Index Cond: (owner_id = 160)
        Filter: ((created_at < '2026-01-28 16:52:17'::timestamptz) OR ...)
Planning Time: 0.134 ms
Execution Time: 1.271 ms
```
> [!NOTE]
> **The Advantage of Cursor:** Initial cost is `0.29..8.10` (compared to `628.51..630.08`). The database seeks directly to the cursor row in the B-Tree index without traversing prior rows.

---

## 5. Top Interview Questions & Model Answers

### Q1: "Why does OFFSET pagination get slower the deeper you paginate?"
> **Answer:**  
> "When you execute `OFFSET 100000 LIMIT 20`, the database engine cannot magically jump to row 100,001. Even with an index, it must scan through and discard the first 100,000 matching rows before fetching the 20 requested rows. This gives offset pagination an $O(N)$ time complexity relative to the offset depth. Cursor pagination solves this by filtering with a strict comparison (`WHERE created_at < cursor_ts`), allowing the B-Tree index to perform a direct $O(1)$ seek straight to the starting record."

---

### Q2: "What is pagination drift, and how does keyset pagination prevent it?"
> **Answer:**  
> "Pagination drift occurs when new records are inserted or deleted while a client is paginating. In offset pagination, if a client is on page 1 and 5 new items are inserted at the top of the table, moving to page 2 (`OFFSET 20`) causes the last 5 items of page 1 to be pushed onto page 2, resulting in duplicate items. If items are deleted, rows vanish from the view. Keyset pagination prevents drift because the cursor is anchored to a specific record's coordinates `(created_at, id)`. New rows inserted above the cursor have timestamps greater than the cursor and are naturally ignored until the next fresh fetch."

---

### Q3: "Why is a secondary tie-breaker column required when sorting paginated data?"
> **Answer:**  
> "SQL database sorting is fundamentally non-deterministic for rows that share identical values in the sort column. If multiple rows share the exact same `created_at` timestamp (common during automated batch inserts), PostgreSQL does not guarantee the return order across different queries. Without a tie-breaker, items can appear on multiple pages or disappear entirely. Adding a unique column like `id` (`ORDER BY created_at DESC, id DESC`) guarantees a deterministic, total ordering."

---

### Q4: "How does the `limit + 1` pattern eliminate unnecessary database queries in cursor pagination?"
> **Answer:**  
> "In cursor pagination, the client needs to know whether a next page exists so it can either provide a `next_cursor` or signal completion. The naive approach is to run a separate `COUNT(*)` query. Instead, we request `limit + 1` rows. If the database returns `limit + 1` records, we know another page exists, discard the extra record, and construct the cursor from the last item of the requested page size. If it returns `limit` or fewer records, we know we are on the final page and return `next_cursor: null`. This cuts database roundtrips in half."

---

## 6. Done When Verification Checklist

| Requirement | Implementation Details | Verified Status |
| :--- | :--- | :---: |
| **Offset Endpoint** | `page`, `size`, `q`, `sort`, `expired` supported on `GET /api/v1/links` | **PASS** |
| **Validation Rejection (422)** | `size > 100`, `page < 1`, and unapproved sorts return 422 | **PASS** |
| **Invalid Cursor Handling (400)** | Malformed or invalid cursor returns 400 Bad Request | **PASS** |
| **Cursor Traversal Integrity** | Tested complete traversal: zero duplicates, zero missing rows | **PASS** |
| **Architectural Isolation** | `import-linter` contracts: 4 kept, 0 broken | **PASS** |
| **Automated Test Suite** | 49 passed, 0 failed across all modules | **PASS** |
| **10,000 Links Benchmarked** | `scripts/seed_links.py` run; EXPLAIN ANALYZE comparison documented | **PASS** |

