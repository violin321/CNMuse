# 阶段 2：CNMuse 艺人订阅防爆仓护栏 Implementation Plan

> **For agentic workers:** After the human approves this plan and the execution method, implement it task by task using the available local workflow. Do not assume missing Superpowers skills or subagent authorization. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add unified, backward-compatible subscription auto-transfer guardrails (`subscription_max_actors_per_video`, `subscription_max_push_per_run`, and consistent `keyword_blacklist` + `duplicate_covered` filtering across scheduled syncs and historical backfills) while still indexing skipped films into the local library.

**Architecture:** Extract a zero-internal-import leaf policy module (`app/subscription_guardrails.py`) used identically by both `MadouScraper.fetch_actor_videos` / `sync_all_subscribed_actors` and `app.jobs._history_transfer_eligible` / `queue_actor_history_transfers`. Both new numeric caps default to `0` (unlimited) to guarantee zero regression for existing subscriptions and tests, while surfacing skip counts cleanly in `sync_summary` notifications and exposing controls in Settings.

**Tech Stack:** Python 3.11+, SQLite3, Vanilla Vue 3 + Tailwind CSS, `unittest`, `node --test`.

**Spec:** [2026-12-06-subscription-guardrails-design.md](file:///Users/violin/Developer/CNMuse/docs/superpowers/specs/2026-12-06-subscription-guardrails-design.md)

## Global Constraints

- Target version: `v1.20.0`; zero new third-party dependencies and zero new mutual import cycles (`test_phase4_architecture.py` stays `<= 7`).
- Default values: `subscription_max_actors_per_video = "0"` (valid integer range `0–20`), `subscription_max_push_per_run = "0"` (valid integer range `0–200`), `keyword_blacklist = "预告,花絮,解说"` (existing default unchanged).
- Guardrails apply only to automatic subscription transfers (`automatic_push` in `fetch_actor_videos` and `queue_actor_history_transfers`). Explicit manual single-film pushes are never blocked, and films blocked by `max_actors` or `max_push_per_run` still persist into `videos`.
- Cross-actor budget: `sync_all_subscribed_actors` shares one single `subscription_max_push_per_run` budget across all subscribed actors in a run.
- Do not commit or push to Git unless explicitly authorized.

## Review Focus

1. **Duplicate verified actor IDs**: if `verified_actor_ids` contains repeated IDs `[1, 1, 2]`, distinct actor count is `2`, not `3`. (Pinned in Task 1 test.)
2. **Case-insensitive + Chinese comma blacklist**: `"预告，花絮\nVR"` must match `"vr 特别版"` and `"最新花絮"`. (Pinned in Task 1 test.)
3. **Cross-actor shared cap in `sync_all_subscribed_actors`**: with `subscription_max_push_per_run=2` across 3 subscribed actors, total auto-pushed videos across the whole run must not exceed `2`, and `sync_summary` must report the guardrail skip breakdown. (Pinned in Task 2 test.)
4. **History backfill `duplicate_covered` + blacklist + duplicate job non-consumption**: `_history_transfer_eligible` must exclude `duplicate_covered`, blacklisted titles, and over-actor-cap films; `queue_actor_history_transfers` must not count already-queued duplicate jobs against the new `max_push_per_run` budget. (Pinned in Task 3 test.)
5. **Settings validation bounds**: fractional strings (`"3.5"`), negatives (`"-1"`), and out-of-range integers (`21` for max actors, `201` for max push) must raise `ValueError`. (Pinned in Task 1 test.)

---

### Task 1: Pure Policy Leaf Module & Settings Validation

**Files:**
- Create: `app/subscription_guardrails.py`
- Modify: `app/database.py:728-735`
- Modify: `app/settings_validation.py:15-26`
- Test: `tests/test_subscription_guardrails.py`

**Interfaces:**
- Consumes: none (zero internal `app.*` imports)
- Produces:
  - `parse_keyword_blacklist(raw: str) -> list[str]`
  - `evaluate_auto_transfer_guardrails(*, title: str, verified_actor_ids: Optional[Sequence[int]], keyword_blacklist: str, max_actors_per_video: int, pushed_so_far: int, max_push_per_run: int) -> dict[str, Any]`
  - `format_guardrail_summary(skipped_counts: Mapping[str, int]) -> str`
  - Settings keys `subscription_max_actors_per_video` (`0–20`, default `"0"`) and `subscription_max_push_per_run` (`0–200`, default `"0"`).

- [ ] **Step 1: Write failing tests for policy parsing, priority order, distinct actor count, and settings range validation**

Create `tests/test_subscription_guardrails.py` testing:
- `parse_keyword_blacklist("预告，花絮\nVR, 预告")` -> `["预告", "花絮", "VR"]`.
- `evaluate_auto_transfer_guardrails`: blacklist match (case-insensitive) beats `max_actors`; distinct actor set `[1, 1, 2]` with `max_actors=2` passes, `[1, 2, 3, 4]` with `max_actors=3` returns `allowed=False, reason="max_actors"`; `pushed_so_far=10` with `max_push_per_run=10` returns `allowed=False, reason="max_push_per_run"`; all caps `0` allows.
- `validate_settings_update` accepts `0`, `3`, `20` for `subscription_max_actors_per_video` and `0`, `10`, `200` for `subscription_max_push_per_run`, and rejects `-1`, `21`, `201`, `"3.5"`.

- [ ] **Step 2: Run test to verify failure**

Run: `.venv/bin/python -m unittest tests/test_subscription_guardrails.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'app.subscription_guardrails'`)

- [ ] **Step 3: Implement `app/subscription_guardrails.py`, `app/database.py` defaults, and `app/settings_validation.py` ranges**

Implement the pure policy functions with exact return shapes and add both keys to `DEFAULT_SETTINGS` and `INTEGER_RANGES`.

- [ ] **Step 4: Run tests to verify Task 1 passes**

Run: `.venv/bin/python -m unittest tests/test_subscription_guardrails.py tests/test_phase4_architecture.py -v`
Expected: PASS

---

### Task 2: Integrate Guardrails into `MadouScraper` Scheduled Sync & `sync_summary`

**Files:**
- Modify: `app/scraper.py:702-1212`
- Modify: `app/notifier.py` (`send_sync_summary` accepts optional `guardrail_skipped` breakdown)
- Test: `tests/test_subscription_guardrails.py`

**Interfaces:**
- Consumes: `app.subscription_guardrails.evaluate_auto_transfer_guardrails`, `format_guardrail_summary`
- Produces:
  - `MadouScraper.fetch_actor_videos(..., push_budget_remaining: Optional[int] = None)` returning `guardrail_skipped: dict[str, int]`
  - `MadouScraper.sync_all_subscribed_actors(...)` sharing `remaining` budget across all subscribed actors and reporting `guardrail_skipped` in `sync_summary`

- [ ] **Step 1: Write failing tests for multi-actor cap preserving DB indexing and cross-actor shared per-run cap**

Add tests in `tests/test_subscription_guardrails.py`:
- `test_fetch_actor_videos_skips_over_actor_cap_push_but_keeps_video_indexed`: sets `subscription_max_actors_per_video="3"`, scrapes 1 film with 4 verified actors and 1 film with 2 verified actors; asserts BOTH films exist in `videos`, only the 2-actor film called `cd2.add_offline_task`, and result `guardrail_skipped["max_actors"] == 1`.
- `test_sync_all_subscribed_actors_shares_push_budget_and_reports_summary`: sets `subscription_max_push_per_run="2"` across 2 subscribed actors; verifies `push_budget_remaining` decrements across actors and `sync_summary` content includes guardrail skip details.

- [ ] **Step 2: Run tests to verify failure**

Run: `.venv/bin/python -m unittest tests/test_subscription_guardrails.py -v`
Expected: FAIL

- [ ] **Step 3: Wire guardrails into `app/scraper.py` and `Notifier.send_sync_summary`**

1. In `fetch_actor_videos`: resolve `effective_max_push` from `push_budget_remaining` if provided else `subscription_max_push_per_run`; when `automatic_push` is active, evaluate `evaluate_auto_transfer_guardrails(...)` before CD2 submission; log clearly, increment `guardrail_skipped[reason]`, and keep the video row intact.
2. In `sync_all_subscribed_actors`: track shared `remaining = max_push` across actors, decrementing by `res["pushed_count"]`, and pass aggregated `guardrail_skipped` into `Notifier.send_sync_summary(...)`.
3. In `Notifier.send_sync_summary`: if `guardrail_skipped` has non-zero entries, append formatted summary line (`防爆仓跳过：N 部（...）`).

- [ ] **Step 4: Run tests to verify Task 2 passes**

Run: `.venv/bin/python -m unittest tests/test_subscription_guardrails.py tests/test_notification_delivery.py -v`
Expected: PASS

---

### Task 3: Integrate Guardrails into History Backfill (`app/jobs.py`) & Settings UI

**Files:**
- Modify: `app/jobs.py:110-176,345-420`
- Modify: `app/templates/index.html:2910-2930`
- Modify: `docs/wiki/05-settings-reference.md`
- Modify: `app/static/help-wiki.js`
- Test: `tests/test_subscription_guardrails.py`

**Interfaces:**
- Consumes: `app.subscription_guardrails.evaluate_auto_transfer_guardrails`, `parse_keyword_blacklist`
- Produces:
  - `_history_transfer_eligible` excludes `duplicate_covered`, `keyword_blacklist`, and `subscription_max_actors_per_video`.
  - `queue_actor_history_transfers` enforces `subscription_max_push_per_run` on newly queued jobs (excluding duplicates) and returns `guardrail_skipped`.

- [ ] **Step 1: Write failing tests for history backfill guardrails**

Add `test_history_transfer_guardrails_exclude_blacklist_duplicate_and_cap_new_jobs` to `tests/test_subscription_guardrails.py` asserting:
- `duplicate_covered`, blacklisted title, and 4-actor film are excluded from `_history_transfer_eligible`;
- with `subscription_max_push_per_run="2"` and 4 eligible films (1 already queued duplicate), `queue_actor_history_transfers` queues exactly 2 new `push_video` jobs and reports `guardrail_skipped["max_push_per_run"] == 1`.

- [ ] **Step 2: Run test to verify failure**

Run: `.venv/bin/python -m unittest tests/test_subscription_guardrails.py -v`
Expected: FAIL

- [ ] **Step 3: Implement `app/jobs.py` guardrails, Settings UI inputs, and Wiki updates**

1. Update `_history_transfer_eligible` & `queue_actor_history_transfers` in `app/jobs.py` and forward `guardrail_skipped` into `Notifier.send_sync_summary` in `_handle_backfill_actor` / `_handle_reconcile_actor`.
2. Add the two numeric inputs (`subscription_max_actors_per_video`, `subscription_max_push_per_run`) with recommended hint text right beside `keyword_blacklist` in `app/templates/index.html`.
3. Document both settings concisely in `docs/wiki/05-settings-reference.md` and `app/static/help-wiki.js`, rebuild `app.css` if needed.

- [ ] **Step 4: Run Stage 2 verification tests**

Run:
```bash
.venv/bin/python -m unittest tests/test_subscription_guardrails.py tests/test_notification_delivery.py tests/test_phase4_architecture.py -v
node --test tests/help-wiki.test.cjs tests/frontend-modules.test.cjs
```
Expected: PASS
