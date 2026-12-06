# 阶段 3：CNMuse 原站实时搜索与 Telegram 发消息订阅/搜片 Implementation Plan

> **For agentic workers:** After the human approves this plan and the execution method, implement it task by task using the available local workflow. Do not assume missing Superpowers skills or subagent authorization. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Enable live `madouqu.com` actor search-and-subscribe and dual-mode (exact code/slug + title keyword) film search-and-import in both the Web UI (Actors & Library pages) and an opt-in, strictly authorized Telegram Bot Long Polling interface (`/sub`, `/search`, direct code, `/status`).

**Architecture:** Extract shared verified video persistence in `app/scraper.py`, build `app/source_search.py` for WP REST live queries + local/Emby cross-referencing + SSRF-safe import/subscribe, expose REST endpoints in `app/routers/search.py`, build `app/telegram_bot.py` on top of `app/source_search.py` with strict Chat ID allowlisting and 30-minute short-token callback dispatch, and add `app/static/modules/source-search.js` to wire live search drawers directly into the existing Actors and Library search bars.

**Tech Stack:** Python 3.11+, FastAPI, SQLite3, Requests, Vanilla Vue 3 + Tailwind CSS, `unittest`, `node --test`.

**Spec:** [2026-12-06-source-live-search-design.md](file:///Users/violin/Developer/CNMuse/docs/superpowers/specs/2026-12-06-source-live-search-design.md)

## Global Constraints

- Target version: `v1.21.0`; zero new third-party dependencies and zero new mutual import cycles (`test_phase4_architecture.py` stays `<= 7`).
- SSRF boundary: all search requests target only configured `base_url`; `tag_url` and `detail_url` on import must pass `canonical_source_url` / `validate_detail_url` against `base_url` + `source_url_aliases` (HTTP 422 on rejection).
- Single-film import never flips `actors.is_subscribed` to `1`; collections, `duplicate_covered`, `in_emby=1`, and magnet-less items skip `auto_push` with an explicit `push_skipped_reason` while still saving verified metadata.
- Telegram Bot security: opt-in via `telegram_bot_commands_enabled` (default `"false"`); silently drops any message or callback whose `chat.id` is not in `{telegram_chat_id} ∪ telegram_allowed_chat_ids`; `callback_data` uses short tokens (`<= 64` bytes, 1800s TTL, max 500 entries); never logs raw `bot<token>` URLs.
- Frontend modularity: `app/static/app.js` stays `< 3100` lines; new `app/static/modules/source-search.js` is registered in `tests/helpers/load_modules.cjs` and cache-busted in `app/templates/index.html` before `app.js`.
- Do not commit or push to Git unless explicitly authorized.

## Review Focus

1. **SSRF & untrusted URLs on import**: `POST /api/search/actors/import-subscribe` and `POST /api/search/videos/import` receiving `https://evil.example/video/tx1/` or `http://127.0.0.1:8000/...` must fail with HTTP 422 before making any network request. (Pinned in Task 2 test.)
2. **Code/slug normalization variants**: searching `"TX-4165"`, `"tx4165"`, or `"jdsy-280"` must generate both hyphenated and non-hyphenated slug probes, place exact matches first, and deduplicate overlapping keyword hits. (Pinned in Task 1 test.)
3. **Unauthorized Telegram Chat IDs & forged/expired callback tokens**: any unapproved `chat.id` gets zero search calls, zero DB writes, and zero replies; expired or unknown callback tokens return an expiry notice without executing any action. (Pinned in Task 3 test.)
4. **Telegram 64-byte `callback_data` limit & token redaction**: even for long Chinese actor names or URLs, every generated `callback_data` stays strictly `<= 64` bytes, and `telegram_allowed_chat_ids` is masked in `get_public_settings()`. (Pinned in Task 3 test.)
5. **Frontend live search race condition**: rapid consecutive online searches must abort or ignore stale in-flight responses so an earlier slow response never overwrites newer search results. (Pinned in Task 4 test.)

---

### Task 1: Shared Verified Video Persistence & `app/source_search.py` Search/Import Core

**Files:**
- Modify: `app/scraper.py` (extract shared `persist_verified_video(detail, *, actor_hint="")`)
- Create: `app/source_search.py`
- Test: `tests/test_source_search.py`

**Interfaces:**
- Consumes: `MadouScraper`, `validate_detail_url`, `canonical_source_url`, `resolve_actor`, `group_members`, `reserve_single_transfer`, `submit_resources`, `Notifier.send_subscription_changed`, `Notifier.send_download_accepted`
- Produces:
  - `code_slug_variants(query: str) -> list[str]`
  - `search_source_actors(q: str, *, limit: int = 20) -> dict[str, Any]`
  - `import_and_subscribe_actor(*, name: str, tag_url: str, wordpress_tag_id: Optional[int] = None, tag_slug: str = "", video_count: int = 0, subscribe: bool = True, start_date: str = "today", backfill_history: bool = False) -> dict[str, Any]`
  - `search_source_videos(q: str, *, limit: int = 20) -> dict[str, Any]`
  - `import_source_video(detail_url: str, *, auto_push: bool = False) -> dict[str, Any]`

- [ ] **Step 1: Write failing tests for actor/video search, slug variants, batch tag resolution, SSRF validation, and single-video import/push**

Create `tests/test_source_search.py` covering:
- `test_code_slug_variants_and_video_search_merges_exact_first_with_batch_tag_lookup`: mocks WP REST `posts?slug=...`, `posts?search=...`, and `tags?include=...`; asserts exact `slug` hit is first, deduped, annotated with `in_local`/`in_emby`, and unknown tag names resolved in 1 batch call.
- `test_search_source_actors_cross_references_local_and_canonical_aliases`: asserts local subscribed actor (including merged alias) returns `exists_locally=True`, `is_subscribed=True`, `canonical_name`, and new remote actor returns `exists_locally=False`.
- `test_import_and_subscribe_actor_rejects_foreign_url_and_subscribes_valid_actor`: asserts foreign domain raises `ValueError`; valid `madouqu.com` tag upserts `actors`, sets `is_subscribed=1`, queues sync job, and sends subscription notification.
- `test_import_source_video_saves_metadata_and_guards_auto_push`: asserts foreign `detail_url` raises `ValueError`; valid single movie with `auto_push=True` persists `videos` without subscribing its actor and submits CD2 task; collection / `in_emby=1` / no-magnet film saves metadata cleanly with `pushed=False` and non-empty `push_skipped_reason`.

- [ ] **Step 2: Run tests to verify failure**

Run: `.venv/bin/python -m unittest tests/test_source_search.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'app.source_search'`)

- [ ] **Step 3: Extract `persist_verified_video` in `app/scraper.py` and implement `app/source_search.py`**

Implement `persist_verified_video` reusing the exact verified DB upsert (`videos`, `video_actors`, `source_links`, `detail_cache`, auto-creating unsubscribed `actors` rows for verified source actors) and build `app/source_search.py` cleanly on top of it with strict URL validation.

- [ ] **Step 4: Run tests to verify Task 1 passes**

Run: `.venv/bin/python -m unittest tests/test_source_search.py tests/test_scraper_detail_url_identity.py -v`
Expected: PASS

---

### Task 2: Search REST API Router (`app/routers/search.py`)

**Files:**
- Create: `app/routers/search.py`
- Modify: `app/api.py` (include `search.router`)
- Test: `tests/test_source_search.py`

**Interfaces:**
- Consumes: `app.source_search.*`
- Produces:
  - `GET /api/search/actors?q=...&limit=20`
  - `POST /api/search/actors/import-subscribe` (`extra="forbid"`)
  - `GET /api/search/videos?q=...&limit=20`
  - `POST /api/search/videos/import` (`extra="forbid"`)

- [ ] **Step 1: Write failing API tests for auth, CSRF, 422 SSRF/schema rejection, and 502 upstream error mapping**

Add `SourceSearchApiTests` to `tests/test_source_search.py` testing unauthenticated 401, invalid `tag_url`/`detail_url` 422, upstream timeout 502, and happy-path JSON responses for all 4 endpoints.

- [ ] **Step 2: Run API tests to verify failure**

Run: `.venv/bin/python -m unittest tests.test_source_search.SourceSearchApiTests -v`
Expected: FAIL (404 Not Found)

- [ ] **Step 3: Implement `app/routers/search.py` and register it in `app/api.py`**

Define strict Pydantic models (`extra="forbid"`) and map `ValueError`/`SourceParseError -> 422`, upstream network errors -> `502` with redacted messages.

- [ ] **Step 4: Run tests to verify Task 2 passes**

Run: `.venv/bin/python -m unittest tests/test_source_search.py -v`
Expected: PASS

---

### Task 3: Telegram Bot Long Polling, Command Parser & Short-Token Callback Handler (`app/telegram_bot.py`)

**Files:**
- Create: `app/telegram_bot.py`
- Modify: `app/database.py` (`telegram_bot_commands_enabled`, `telegram_allowed_chat_ids` in `DEFAULT_SETTINGS` and `SECRET_SETTING_KEYS`)
- Modify: `app/settings_validation.py` (validate `telegram_bot_commands_enabled` bool + `telegram_allowed_chat_ids` comma-separated integer IDs)
- Modify: `app/api.py` (call `sync_telegram_bot_poller()` in lifespan startup/shutdown and after `POST /api/settings`)
- Test: `tests/test_telegram_bot_commands.py`

**Interfaces:**
- Consumes: `app.source_search.*`, `app.network_proxy.proxy_map`, `app.database.get_setting`, `app.database.get_db`
- Produces:
  - `parse_bot_command(text: str) -> Optional[dict[str, str]]` (`sub` / `search` / `status` / `help`)
  - `allowed_chat_ids(settings: Mapping[str, Any]) -> set[str]`
  - `TelegramBotService.handle_update(update: dict[str, Any]) -> dict[str, Any]`
  - `sync_telegram_bot_poller()` & `stop_telegram_bot_poller()`

- [ ] **Step 1: Write failing tests for command parsing, strict Chat ID auth, 64-byte token buttons, callback execution, expiry, and settings validation**

Create `tests/test_telegram_bot_commands.py` covering:
- `parse_bot_command` for `/sub NANA`, `/actor 玩偶姐姐`, `订阅 NANA`, `/search 丝袜`, `搜片 丝袜`, direct code `TX-4165` / `jdsy-280`, `/status`, `/help`, and ignoring unrelated chatter.
- Unauthorized `chat.id` produces 0 outbound calls and 0 DB writes on both `message` and `callback_query`.
- Authorized `/sub NANA` produces `inline_keyboard` with all `callback_data` `<= 64` bytes; clicking `sub:<token>:today` calls `import_and_subscribe_actor` with `start_date="today"`; clicking expired/unknown token replies expiry message without mutation.
- Authorized direct code `TX-4165` produces film card + `vid:<token>:push` button; clicking it calls `import_source_video(detail_url, auto_push=True)`.
- `telegram_allowed_chat_ids` rejects `"abc"` and is masked in `get_public_settings()`.

- [ ] **Step 2: Run tests to verify failure**

Run: `.venv/bin/python -m unittest tests/test_telegram_bot_commands.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'app.telegram_bot'`)

- [ ] **Step 3: Implement `app/telegram_bot.py`, settings keys/validation, and lifespan/settings-save poller lifecycle**

Implement `TelegramBotService` with bounded LRU token store (500 entries, 1800s TTL), `answerCallbackQuery`, `setMyCommands`, exponential backoff `(5, 15, 30, 60)` on polling errors, strict redaction, and clean `threading.Event` shutdown. Wire `sync_telegram_bot_poller()` in `app/api.py` (never spawning threads during tests where `start_scheduler` is patched or `telegram_bot_commands_enabled` is `"false"`).

- [ ] **Step 4: Run tests to verify Task 3 passes**

Run: `.venv/bin/python -m unittest tests/test_telegram_bot_commands.py tests/test_phase4_architecture.py -v`
Expected: PASS

---

### Task 4: Frontend Live Source Search Module, Actors/Library Panels, Telegram Bot Settings & Wiki

**Files:**
- Create: `app/static/modules/source-search.js`
- Modify: `tests/helpers/load_modules.cjs` (add `'source-search.js'`)
- Modify: `tests/frontend-modules.test.cjs` (assert `createSourceSearchModule`)
- Modify: `app/templates/index.html` (script tag, Actors & Library "搜原站" buttons + collapsible result drawers + empty-state CTA, Settings TG Bot toggle + allowed chat IDs)
- Modify: `app/static/app.js` (mount `createSourceSearchModule`, keep `< 3100` lines)
- Modify: `app/static/custom.css` (compact result drawer styles)
- Modify: `docs/wiki/04-actors-library-and-tasks.md`, `docs/wiki/05-settings-reference.md`, `app/static/help-wiki.js`
- Create: `tests/source-search.test.cjs`

**Interfaces:**
- Consumes: `GET /api/search/actors`, `POST /api/search/actors/import-subscribe`, `GET /api/search/videos`, `POST /api/search/videos/import`
- Produces:
  - `root.CNMuseModules.createSourceSearchModule(ctx)` returning `sourceActorSearch`, `sourceVideoSearch`, `searchSourceActors`, `closeSourceActorSearch`, `importSourceActor`, `searchSourceVideos`, `closeSourceVideoSearch`, `importSourceVideo`.

- [ ] **Step 1: Write failing Node tests for live search race protection, actor import/subscribe, and video import/push state updates**

Create `tests/source-search.test.cjs` testing:
- Rapid second `searchSourceActors` aborts/invalidates stale response so newer results win.
- `importSourceActor(item, { subscribe: true, start_date: 'today' })` posts to `/api/search/actors/import-subscribe`, marks item `is_subscribed = true`, and refreshes actor list.
- `importSourceVideo(item, true)` posts to `/api/search/videos/import` with `{ detail_url, auto_push: true }`, updates card state (`in_local = true`, `download_status = 'success'`), and refreshes library list.

- [ ] **Step 2: Run Node tests to verify failure**

Run: `node --test tests/source-search.test.cjs`
Expected: FAIL

- [ ] **Step 3: Implement `source-search.js`, wire UI panels + Telegram Bot settings, update Wiki, and rebuild `app.css`**

1. Implement `app/static/modules/source-search.js` and add it to `tests/helpers/load_modules.cjs`, `tests/frontend-modules.test.cjs`, and `app/templates/index.html` before `app.js`.
2. Add Actors & Library "搜原站" buttons, collapsible live result panels, empty-state quick-search buttons, and Telegram Bot command toggle + whitelist input in Settings → Telegram card.
3. Update `docs/wiki/04-actors-library-and-tasks.md`, `docs/wiki/05-settings-reference.md`, and `app/static/help-wiki.js`, then run `npm run build:css`.

- [ ] **Step 4: Run full Stage 2 + Stage 3 regression verification**

Run:
```bash
node --test tests/*.test.cjs
.venv/bin/python -m unittest discover -s tests -q
```
Expected: All Python and Node tests PASS with 0 failures and clean `git diff --stat`.
