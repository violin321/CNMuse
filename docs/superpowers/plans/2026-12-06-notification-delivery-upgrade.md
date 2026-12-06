# 阶段 1：CNMuse 通知交付体系升级 Implementation Plan

> **For agentic workers:** After the human approves this plan and the execution method, implement it task by task using the available local workflow. Do not assume missing Superpowers skills or subagent authorization. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Upgrade CNMuse's notification subsystem to support independent multi-channel event routing, SQLite-backed delivery outbox with 3-step backoff retries, Telegram `has_spoiler` cover protection, `cnmuse_public_url`-driven deep-link buttons, and batch sync/Emby digest summaries while preserving 100% legacy single-channel compatibility.

**Architecture:** All notifications continue to persist first in `app_notifications`. A dedicated routing and outbox module (`app/notification_delivery.py`) resolves active channels from `notification_channels_json` (falling back seamlessly to legacy `webhook_enabled` + `webhook_type`), enqueues `(notification_id, channel)` rows into `notification_deliveries`, attempts immediate delivery for synchronous callers (`Notifier.send_notification`) or defers to an independent 10-second scheduler worker (`job_notification_delivery`) for transactional/batch callers, and retries failures at `30s → 120s → 600s` up to 3 attempts.

**Tech Stack:** Python 3.11+, FastAPI, SQLite3, APScheduler, Requests, Vanilla Vue 3 + Tailwind CSS (frontend), `pytest`, `node --test`.

**Spec:** [2026-12-06-notification-delivery-upgrade-design.md](file:///Users/violin/Developer/CNMuse/docs/superpowers/specs/2026-12-06-notification-delivery-upgrade-design.md)

## Global Constraints

- Target version: `v1.19.0`; zero new third-party Python or Node dependencies.
- Backward compatibility: when `notification_channels_json` is empty and legacy `webhook_enabled == "true"`, the legacy `webhook_type` channel maps to `enabled=True` with all 4 event groups (`review_alerts`, `emby_ready`, `sync_digest`, `transfer_process`) so existing callers and tests keep working unchanged; newly toggled-on channels in the UI default to the 3 calm groups (`review_alerts`, `emby_ready`, `sync_digest`).
- Secret redaction: plaintext tokens, keys, and webhook URLs must never appear in `app_notifications`, `notification_deliveries`, API responses, or `system_logs`.
- Outbox retry schedule: exact backoff delays `(30, 120, 600)` seconds, `max_attempts = 3`; `delivery_failed` is written to `app_notifications` once when exhausted and must never re-enter external delivery routing.
- Emby batch threshold: `1 <= len(newly_imported) < 5` sends individual `emby_imported` cards; `len(newly_imported) >= 5` suppresses individual external pushes and sends 1 `sync_summary` card.
- Idle batch syncs (`new_found == 0 and submitted == 0 and review_required == 0 and failed == 0`) emit neither external pushes nor in-app notification rows.
- Do not commit or push to Git unless explicitly authorized by the user.

## Review Focus

1. **Multi-channel webhook URL bleed**: enabling both `wecom` and `generic` (or `feishu`/`dingtalk`) when only legacy `webhook_url` is set must not send `wecom` payloads to a `generic` webhook — legacy fallback to `webhook_url` is only allowed when `webhook_type` matches that channel. (Pinned in Task 2 test.)
2. **Duplicate delivery on deduped in-app notification**: when `app_notifications` hits `ON CONFLICT(dedupe_key) DO NOTHING`, `dispatch_event` must not enqueue a second `notification_deliveries` row or resend externally. (Pinned in Task 3 test.)
3. **Long Telegram caption split + button duplication**: when a Telegram message with cover exceeds 900 chars (`sendPhoto` + `sendMessage`), `reply_markup` must attach only to the follow-up `sendMessage` and never duplicate on both messages. (Pinned in Task 2 test.)
4. **Malformed or adversarial `notification_channels_json` / `cnmuse_public_url` / deep-link URL query**: invalid JSON, unknown channel names, unknown event groups, non-http(s) URLs, or unknown `?tab=` values must be rejected by settings validation or safely ignored by the frontend router. (Pinned in Task 1 & Task 5 tests.)
5. **Retry endpoint guardrails**: `POST /api/notifications/deliveries/{id}/retry` on a nonexistent id returns `404`, on an already `sent` or `pending` delivery returns `409`, and never creates duplicate delivery rows. (Pinned in Task 3 test.)

---

### Task 1: Schema, Settings Validation & Multi-Channel Routing Module

**Files:**
- Create: `app/notification_delivery.py`
- Modify: `app/schema.py:220-235`
- Modify: `app/database.py:674-825`
- Modify: `app/settings_validation.py:8-193`
- Test: `tests/test_notification_delivery.py`

**Interfaces:**
- Consumes: `app.database.get_db`, `app.database.get_all_settings`, `app.settings_validation.validate_settings_update`
- Produces:
  - `SUPPORTED_CHANNELS = ("telegram", "bark", "wecom", "feishu", "dingtalk", "serverchan", "generic")`
  - `EVENT_GROUPS = ("review_alerts", "emby_ready", "sync_digest", "transfer_process")`
  - `DEFAULT_NEW_CHANNEL_EVENTS = ("review_alerts", "emby_ready", "sync_digest")`
  - `event_group_for(event_type: str) -> Optional[str]` (returns `None` for `delivery_failed` and `test`)
  - `resolve_notification_channels(settings: Mapping[str, Any]) -> dict[str, dict[str, Any]]`
  - `validate_notification_channels_json(value: str) -> str`
  - `matching_channels_for_event(event_type: str, settings: Mapping[str, Any]) -> list[str]`
  - SQLite table `notification_deliveries` with `UNIQUE(notification_id, channel)` and indexes `idx_notification_deliveries_due`, `idx_notification_deliveries_nid`

- [ ] **Step 1: Write failing tests for schema, validation, legacy migration, and event-group routing**

Create `tests/test_notification_delivery.py` with unit tests:
- `test_notification_deliveries_schema_created_idempotently`: calls `init_db()` twice, verifies `notification_deliveries` columns and `UNIQUE(notification_id, channel)` constraint.
- `test_legacy_settings_map_to_active_channel_with_all_groups`: with empty `notification_channels_json`, `webhook_enabled="true"`, `webhook_type="telegram"`, asserts `resolve_notification_channels()` enables only `telegram` with all 4 groups; with `webhook_enabled="false"`, all 7 channels disabled.
- `test_validate_notification_channels_json_rejects_unknown_channel_and_group`: asserts `validate_settings_update` accepts valid JSON and raises `ValueError` for invalid JSON, unknown channel `"sms"`, unknown group `"spam"`, or invalid `cnmuse_public_url="javascript:alert(1)"`.
- `test_event_group_mapping_and_delivery_failed_never_routes`: asserts `emby_imported -> "emby_ready"`, `mdc_metadata_conflict -> "review_alerts"`, `sync_summary -> "sync_digest"`, `download_push -> "transfer_process"`, `delivery_failed -> None`.
- `test_wecom_webhook_url_is_secret_and_masked_in_public_settings`: saves `wecom_webhook_url`, asserts `get_public_settings()` returns `wecom_webhook_url == ""` and `wecom_webhook_url_configured is True`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_notification_delivery.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'app.notification_delivery'`)

- [ ] **Step 3: Implement schema, settings keys, validation, and routing module**

1. In `app/schema.py` (`init_notification_schema`), add idempotent `CREATE TABLE IF NOT EXISTS notification_deliveries (...)` and its two indexes per Spec Section 4.1.
2. In `app/database.py`:
   - Add `telegram_template_emby_imported` and `telegram_template_sync_summary` to `DEFAULT_TELEGRAM_TEMPLATES` and `DEFAULT_SETTINGS`.
   - Add `notification_channels_json: ""`, `telegram_spoiler: "false"`, `cnmuse_public_url: ""`, `wecom_webhook_url: ""` to `DEFAULT_SETTINGS`.
   - Add `"wecom_webhook_url"` to `SECRET_SETTING_KEYS`.
   - In `get_public_settings()`, include resolved `"notification_channels"` (parsed dict from `resolve_notification_channels(settings)`) alongside `notification_channels_json` so the frontend does not need to duplicate legacy fallback logic.
3. In `app/settings_validation.py`:
   - Add `"telegram_spoiler"` to `BOOLEAN_KEYS`.
   - Add `"cnmuse_public_url"`, `"wecom_webhook_url"` to `URL_KEYS` and `OPTIONAL_URL_KEYS`.
   - Validate `"notification_channels_json"` via `validate_notification_channels_json(value)` and sync `merged["webhook_enabled"] = "true" if any_enabled else "false"` when `notification_channels_json` is explicitly updated.
4. Create `app/notification_delivery.py` implementing the `Produces` interface cleanly with explicit mappings and zero side effects.

- [ ] **Step 4: Run tests to verify Task 1 passes**

Run: `pytest tests/test_notification_delivery.py tests/test_settings_validation.py -v`
Expected: PASS

---

### Task 2: Telegram Spoiler, Deep-Link Buttons, Per-Channel Delivery & Single-Channel Test API

**Files:**
- Modify: `app/notifier.py:1-499`
- Modify: `app/routers/system.py:157-160,255-258`
- Test: `tests/test_notification_delivery.py`

**Interfaces:**
- Consumes: `app.notification_delivery.resolve_notification_channels`, `app.notification_delivery.SUPPORTED_CHANNELS`
- Produces:
  - `Notifier.build_telegram_reply_markup(event_type: str, extra: Optional[Dict[str, Any]], public_url: str) -> Optional[Dict[str, Any]]`
  - `Notifier.deliver_to_channel(channel: str, title: str, content: str, *, cover_url: Optional[str] = None, event_type: str = "info", extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]`
  - `Notifier.send_test_notification(channel: Optional[str] = None) -> Dict[str, Any]`
  - `POST /api/settings/test-notification` and `POST /api/services/test-notification` accepting optional body `{"channel": "..."}` or query `?channel=...`

- [ ] **Step 1: Write failing tests for Telegram spoiler, deep-link markup, webhook isolation, and per-channel test API**

Add tests to `tests/test_notification_delivery.py`:
- `test_telegram_spoiler_sent_for_remote_url_and_cached_upload`: sets `telegram_spoiler="true"`, mocks `requests.post`; verifies remote `sendPhoto` JSON includes `"has_spoiler": True`, and when remote fails and falls back to cached cover upload, `form_data` includes `"has_spoiler": "true"`.
- `test_telegram_reply_markup_deep_links_and_no_duplicate_on_split`: with `cnmuse_public_url="https://cnmuse.example.test"`, verifies `collection_review` builds `🔧 打开工作台处理` (`/?tab=workbench&q=TX-4165`) + `🔗 打开原站`, `emby_imported` builds `🎬 在片库查看` (`/?tab=library&q=TX-4165`); when caption > 900 chars triggers photo+text split, asserts `reply_markup` appears ONLY on `sendMessage` and NOT on `sendPhoto`; when `cnmuse_public_url=""`, asserts no `reply_markup` is attached.
- `test_wecom_and_generic_webhook_isolation`: sets `webhook_type="generic"`, `webhook_url="https://generic.test/hook"`, `wecom_webhook_url=""`, asserts `deliver_to_channel("wecom", ...)` fails with `"未配置企业微信 Webhook"` instead of posting to `generic.test`; when `webhook_type="wecom"` and `wecom_webhook_url=""`, asserts legacy fallback to `webhook_url` works.
- `test_test_notification_endpoint_targets_explicit_channel`: calls `POST /api/settings/test-notification` with `{"channel": "bark"}` even when `webhook_type="telegram"`, verifies only Bark endpoint is invoked and returns channel receipt.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_notification_delivery.py -k "telegram_spoiler or reply_markup or isolation or explicit_channel" -v`
Expected: FAIL

- [ ] **Step 3: Implement `build_telegram_reply_markup`, `deliver_to_channel`, `emby_imported`/`sync_summary` formatters, and `channel` test parameter**

1. In `app/notifier.py`:
   - Add `emby_imported` (`telegram_template_emby_imported`) and `sync_summary` (`telegram_template_sync_summary`) template lookups and built-in fallback HTML formatters in `format_telegram_message`.
   - Implement `build_telegram_reply_markup(event_type, extra, public_url)` per Spec Section 5.2 (validate `public_url` starts with `http://` or `https://`, URL-encode `code`, validate `detail_url` scheme before adding `打开原站`).
   - Extract `deliver_to_channel(channel, title, content, *, cover_url=None, event_type="info", extra=None)` handling all 7 channels cleanly:
     - `telegram`: support `telegram_spoiler` (`has_spoiler`) on both JSON & multipart `sendPhoto`, attach `reply_markup` once (on `sendPhoto` when `len(msg) <= 900`, else only on `sendMessage`).
     - `wecom`: read `wecom_webhook_url` first, falling back to `webhook_url` only if `get_setting("webhook_type", "").lower() == "wecom"`.
     - `feishu`: read `feishu_webhook_url` first, falling back to `webhook_url` only if `get_setting("webhook_type", "").lower() == "feishu"`.
     - `dingtalk`: read `dingtalk_access_token` first, falling back to `webhook_url` only if `get_setting("webhook_type", "").lower() == "dingtalk"`.
     - `generic`: read `webhook_url` only.
     - `bark`, `serverchan`: unchanged payload/checks.
   - Update `send_test_notification(channel=None)` to resolve target channel (explicit `channel` > first enabled channel > legacy `webhook_type`) and call `deliver_to_channel` directly (no outbox retry row).
2. In `app/routers/system.py`:
   - Update `POST /api/settings/test-notification` and `POST /api/services/test-notification` to accept optional `channel: Optional[str]` from query or JSON body (`TestNotificationModel`), returning HTTP 422 if channel is not in `SUPPORTED_CHANNELS`.

- [ ] **Step 4: Run tests to verify Task 2 passes**

Run: `pytest tests/test_notification_delivery.py tests/test_control_plane.py -k "notif or webhook or telegram or isolation or explicit_channel" -v`
Expected: PASS

---

### Task 3: Outbox Queue, Backoff Retry Worker, Notification Snapshot Deliveries & Manual Retry API

**Files:**
- Modify: `app/notification_delivery.py`
- Modify: `app/notifier.py`
- Modify: `app/notifications.py:19-157`
- Modify: `app/scheduler.py:244-359`
- Modify: `app/routers/notifications.py:1-71`
- Test: `tests/test_notification_delivery.py`

**Interfaces:**
- Consumes: `Notifier.deliver_to_channel`, `app.notifications.record`, `app.notification_delivery.matching_channels_for_event`
- Produces:
  - `RETRY_BACKOFF_SECONDS = (30, 120, 600)`
  - `enqueue_deliveries(conn, notification_id: int, *, event_type: str, title: str, content: str, cover_url: str = "", extra: Optional[Dict[str, Any]] = None) -> list[int]`
  - `dispatch_notification(title: str, content: str, *, cover_url: Optional[str] = None, event_type: str = "info", extra: Optional[Dict[str, Any]] = None, code: str = "", job_id: Optional[int] = None, dedupe_key: Optional[str] = None, defer: bool = False) -> Dict[str, Any]`
  - `process_due_deliveries(*, limit: int = 20, delivery_ids: Optional[list[int]] = None, now: Optional[datetime] = None) -> Dict[str, Any]`
  - `retry_delivery(delivery_id: int) -> Dict[str, Any]` (raises `LookupError` for missing id, `ValueError` for non-failed status)
  - `app.scheduler.request_delivery_wakeup()` + `job_notification_delivery` (10s interval)
  - `GET /api/notifications` includes `deliveries` list per item
  - `POST /api/notifications/deliveries/{delivery_id}/retry`

- [ ] **Step 1: Write failing tests for outbox enqueue, dedupe suppression, 3-attempt backoff, `delivery_failed` non-recursion, and retry API**

Add tests to `tests/test_notification_delivery.py`:
- `test_dispatch_multi_channel_routing_and_dedupe_prevents_duplicate_delivery`: enables `telegram` (`emby_ready`) and `bark` (`review_alerts`); dispatches `mdc_metadata_conflict` with `dedupe_key="k1"` twice; asserts only `bark` received 1 delivery row and second deduped call enqueued 0 rows.
- `test_outbox_backoff_retries_and_exhaustion_records_delivery_failed_without_loop`: mocks `deliver_to_channel` failing 3 times; advances `now` across `+30s`, `+120s`, `+600s`; asserts `attempt` progresses `1 -> 2 -> 3`, final `status="failed"`, exactly 1 `delivery_failed` row written in `app_notifications`, and 0 delivery rows created for `delivery_failed`.
- `test_retry_delivery_api_guards_and_resends`: asserts `POST /api/notifications/deliveries/999999/retry` -> `404`; calling retry on `sent` delivery -> `409`; calling retry on `failed` delivery resets `status="pending", attempt=0` and succeeds on next worker run.
- `test_notifications_snapshot_includes_delivery_badges_without_secrets`: verifies `GET /api/notifications` returns `deliveries` array per item and contains no token/webhook strings even when last_error occurred.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_notification_delivery.py -k "outbox or dedupe or retry_delivery or delivery_badges" -v`
Expected: FAIL

- [ ] **Step 3: Implement outbox lifecycle, scheduler delivery worker, and notification router integration**

1. In `app/notification_delivery.py`:
   - Implement `_sanitize_extra(extra)` keeping only display-safe allowlisted keys (`code`, `title`, `actor`, `category`, `publish_time`, `dest_folder`, `detail_url`, `overview`, `transfer_label`, `subscription_range`, `history_mode`, `sync_mode`, `summary_stats`, `candidate_count`) with redaction applied.
   - Implement `enqueue_deliveries`, `process_due_deliveries` (single-flight lock, `RETRY_BACKOFF_SECONDS = (30, 120, 600)`, exhaustion writes 1 `delivery_failed` row via `notifications.record(..., dedupe_key=f"delivery-failed:{delivery_id}")` without enqueuing deliveries), `retry_delivery`, and `deliveries_for_notifications(conn, notification_ids)`.
2. In `app/notifier.py`:
   - Route `Notifier.send_notification(...)` through `dispatch_notification(..., defer=False)` so direct callers & legacy tests still receive immediate `{"success": True/False, ...}` while failed deliveries stay queued in `notification_deliveries` for background backoff retry.
   - Add `Notifier.send_emby_imported(video)` and `Notifier.send_sync_summary(scope_label, stats, *, code="", dedupe_key=None, defer=False)`.
3. In `app/notifications.py`:
   - Enrich `snapshot()` with `deliveries` map from `deliveries_for_notifications(conn, [item['id'] for item in items])`.
   - In `record_job_result(...)` and `record(...)` when `deliver=True`, call `enqueue_deliveries(...)` and schedule `request_delivery_wakeup()` after transaction commit (defer=True so SQLite locks are never held across HTTP).
4. In `app/scheduler.py`:
   - Add `job_notification_delivery` (10s interval, `max_instances=1`, `coalesce=True`, registered alongside `_add_worker` regardless of `scheduler_enabled`) and `request_delivery_wakeup()` (debounced immediate trigger).
5. In `app/routers/notifications.py`:
   - Add `POST /api/notifications/deliveries/{delivery_id}/retry` mapping `LookupError -> 404` and `ValueError -> 409`.

- [ ] **Step 4: Run tests to verify Task 3 passes**

Run: `pytest tests/test_notification_delivery.py tests/test_notifications.py -v`
Expected: PASS

---

### Task 4: Batch Sync Summaries (`sync_summary`), Quiet Idle Runs & Emby Batch Collapse

**Files:**
- Modify: `app/scraper.py:702-1194`
- Modify: `app/jobs.py:345-530`
- Modify: `app/emby_client.py:324-388`
- Test: `tests/test_notification_delivery.py`

**Interfaces:**
- Consumes: `Notifier.send_sync_summary`, `Notifier.send_emby_imported`, `app.notification_delivery.enqueue_deliveries`, `app.scheduler.request_delivery_wakeup`
- Produces:
  - `MadouScraper.fetch_actor_videos(..., suppress_item_notify: bool = False)`
  - `Notifier.send_sync_summary` emitted once per batch sync / backfill / reconcile run when any counter is non-zero; silent when all counters are zero.
  - `EmbyClient.sync_all_library_items()` external routing: `< 5` newly imported -> individual `emby_imported` deliveries (deferred); `>= 5` newly imported -> 1 `sync_summary` delivery (deferred).

- [ ] **Step 1: Write failing tests for batch sync suppression, quiet idle runs, and Emby `< 5` vs `>= 5` collapse**

Add tests to `tests/test_notification_delivery.py`:
- `test_batch_actor_sync_suppresses_item_push_and_emits_single_summary`: simulates `sync_all_subscribed_actors` pushing 3 videos; asserts 0 `download_push` deliveries were created and exactly 1 `sync_summary` delivery was created with counts (`submitted=3`).
- `test_batch_actor_sync_idle_run_stays_silent`: simulates `sync_all_subscribed_actors` with `new_found=0, submitted=0, review_required=0, failed=0`; asserts 0 `app_notifications` and 0 `notification_deliveries` rows created.
- `test_emby_sync_small_batch_sends_individual_and_large_batch_collapses`: runs `sync_all_library_items()` with 2 newly matched videos -> asserts 2 `emby_imported` deliveries enqueued; runs with 6 newly matched videos -> asserts 0 `emby_imported` external deliveries and 1 `sync_summary` delivery enqueued (while all 6 remain recorded in `app_notifications`).

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_notification_delivery.py -k "batch_actor_sync or emby_sync_" -v`
Expected: FAIL

- [ ] **Step 3: Wire batch suppression, sync summary emission, and Emby deferred delivery**

1. In `app/scraper.py`:
   - Add `suppress_item_notify: bool = False` to `fetch_actor_videos(...)`; skip `Notifier.send_download_accepted` at line 1055 when `suppress_item_notify=True`.
   - In `sync_all_subscribed_actors(...)`, pass `suppress_item_notify=True`, aggregate `actors`, `new_found`, `submitted`, `skipped`, `review_required`, `failed`, and call `Notifier.send_sync_summary("订阅艺人定时同步", stats, defer=True)` only when any non-skipped activity/failure occurred.
2. In `app/jobs.py`:
   - In `sync_actor` (`automatic=True`), `backfill_actor`, and `reconcile_actor`: pass `suppress_item_notify=True` (and skip per-item `Notifier.send_download_accepted` at line 515 during batch backfill transfer), then emit 1 `Notifier.send_sync_summary(...)` when non-idle.
   - Ensure `mdc_metadata_conflict` / `mdc_failed` / `source_error` / `resource_update` notifications also enqueue external `review_alerts` deliveries (deferred).
3. In `app/emby_client.py`:
   - Collect `newly_imported` video dicts during the transaction in `sync_all_library_items()`.
   - Keep writing each individual `emby_imported` row into `app_notifications`.
   - Inside the same commit: if `1 <= len(newly_imported) < 5`, enqueue `emby_imported` deliveries (with `cover_url` and `code`/`actor`/`title` extra) for each item; if `len(newly_imported) >= 5`, record 1 `sync_summary` row and enqueue 1 summary delivery listing total count + up to 8 sample `code + title` lines.
   - After `conn.commit()`, call `request_delivery_wakeup()` if any deliveries were enqueued.

- [ ] **Step 4: Run tests to verify Task 4 passes**

Run: `pytest tests/test_notification_delivery.py tests/test_emby*.py -v`
Expected: PASS

---

### Task 5: Frontend Multi-Channel Settings UI, Delivery Badges/Retry & URL Deep-Link Navigation

**Files:**
- Modify: `app/templates/index.html:2400-2515,3907-3950`
- Modify: `app/static/app.js`
- Modify: `app/static/custom.css`
- Create: `tests/frontend/notification-delivery.test.mjs`

**Interfaces:**
- Consumes: `GET /api/settings` (`notification_channels`, `telegram_spoiler`, `cnmuse_public_url`, `wecom_webhook_url_configured`, new templates), `POST /api/settings`, `POST /api/settings/test-notification` (`{channel}`), `GET /api/notifications` (`item.deliveries`), `POST /api/notifications/deliveries/{id}/retry`
- Produces:
  - Helper functions exported/testable in frontend module or `app.js`: channel routing state normalizer, URL deep-link query parser (`?tab=workbench&q=TX-4165` with tab allowlist), delivery status badge formatter.
  - 7 collapsible channel cards in Settings → 消息通知 with independent enable toggle, 4 event-group checkboxes, channel credentials, TG `telegram_spoiler` toggle, and per-channel `测试此通道` button.
  - Per-item delivery status pills + `重发` action inside `#notifications-dialog`.

- [ ] **Step 1: Write failing Node tests for multi-channel settings state, deep-link parsing, and retry UI helpers**

Create `tests/frontend/notification-delivery.test.mjs` covering:
- Normalizing `notification_channels` when toggling a new channel on (defaults to 3 calm groups `review_alerts`, `emby_ready`, `sync_digest`) vs preserving explicit selections and serializing to `notification_channels_json`.
- Parsing `?tab=workbench&q=TX-4165` -> `{tab: "workbench", q: "TX-4165"}`, `?tab=library&q=HKD-20` -> `{tab: "library", q: "HKD-20"}`, and rejecting unknown `?tab=evil` -> `null`.
- Formatting delivery status badges (`sent` / `pending` / `failed`) and exposing retry affordance only for `failed`.

- [ ] **Step 2: Run Node test to verify it fails**

Run: `node --test tests/frontend/notification-delivery.test.mjs`
Expected: FAIL

- [ ] **Step 3: Implement settings multi-channel cards, notification center badges/retry, and deep-link navigation**

1. Create a small shared helper `app/static/modules/notification-config.js` (imported/loaded alongside `app.js` and tested directly by Node) containing `EVENT_GROUP_OPTIONS`, `DEFAULT_NEW_CHANNEL_EVENTS`, `normalizeNotificationChannels`, `serializeNotificationChannels`, `parseDeepLinkQuery`, and `formatDeliveryBadge`.
2. Update `app/templates/index.html` (Settings → 消息通知 section + `#notifications-dialog` delivery badges & retry button) and `app/static/app.js` (wire `notificationChannels`, `toggleNotificationChannel`, `toggleChannelEventGroup`, `testNotificationChannel(channel)`, `retryNotificationDelivery(delivery)`, and `applyInitialDeepLink()` on mount with `history.replaceState`).
3. Add clean, minimal CSS rules in `app/static/custom.css` for channel cards, event-group pills, and delivery status badges (matching existing Apple/translucent light & dark theme tokens).

- [ ] **Step 4: Run Node tests to verify Task 5 passes**

Run: `node --test tests/frontend/*.test.mjs`
Expected: PASS

---

### Task 6: Full Regression Verification & Wiki Update

**Files:**
- Modify: `docs/wiki/05-settings-and-integrations.md` (briefly document multi-channel routing, TG spoiler, and `cnmuse_public_url` deep links)
- Modify: `app/static/help-wiki.js` (sync the Settings wiki section if embedded)

**Interfaces:**
- Consumes: All tasks 1–5
- Produces: Clean full Python + Node test green run, verified syntax & asset hygiene.

- [ ] **Step 1: Update settings documentation in Wiki**

Add a concise note in `docs/wiki/05-settings-and-integrations.md` and `app/static/help-wiki.js` covering multi-channel event routing, Telegram Spoiler, `cnmuse_public_url` deep links, and delivery retry badges.

- [ ] **Step 2: Run full Python and Node regression test suites**

Run:
```bash
pytest -q
node --test tests/frontend/*.test.mjs
```
Expected: All existing + new Python and Node tests PASS with 0 failures and 0 skipped regressions.

- [ ] **Step 3: Diff & hygiene check**

Run: `git status -sb && git diff --stat`
Verify no untracked temp files, no hardcoded secrets, and clean module boundaries. (Wait for user authorization before committing/pushing/deploying to OVH.)
