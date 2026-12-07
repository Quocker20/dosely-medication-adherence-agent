# Chatbot hardening: decisions

Scope: chat-only features, tool calling and safety guardrails in `src/chatbot/`. RAG content and knowledge sync are out of scope (RAG code stays untouched unless a non-RAG fix requires it).
Branch: `claude/chatbot-hardening` (from `main` 377bb44).
Rule: change user-visible behavior only when needed for correctness or safety. Every decision taken during the work is logged here, one line each.

## Roadmap

| Phase | Work | Mode |
|---|---|---|
| 0 | Baseline: 16 chatbot tests fail (graph 9, medication_mapping 3, safety_guard 2, scheduled_drug_info 1, scope_guard 1); 242 pass | Orchestrator |
| 1 | Fix the 12 non-RAG failures (graph, safety_guard, scope_guard). RAG-related failures (medication_mapping, scheduled_drug_info) only if the cause is not knowledge data | 1 agent |
| 2a | Safety lane: Red Alert from chat with anti-spam, keyword matching on folded text with negation and severity tiers, recent-turn context for the LLM layer, scope and safety LLM in parallel | test-writer agent, then impl agent |
| 2b | Chat and tool lane: `agent_node` prompt matches no-tool reality, remove error-text leaks, remove dead `classify_intent` node from graph, read-only adherence stats intent, output_guard and abuse-list boundary fixes | test-writer agent, then impl agent |
| 3 | Merge lanes, full test run (chatbot + backend) | Orchestrator |
| 4 | Verify agent: conflicts between lanes and with backend (SOS service SEC-09, alert service, idempotency, tool_authorization, chat_service) | 1 agent |
| 5 | Fix findings, push branch | agent + orchestrator |

## Decisions

- D01: Work on branch `claude/chatbot-hardening`; push the branch, do not merge into `main` (chatbot belongs to a teammate; the merge needs a human look).
- D02: `record_dose_action` via chat is NOT added. Dose marking already exists in the app UI; a chat write path adds an injection surface and changes how users act. Keep the `fabricated_medication_status` block.
- D03: Bulk consolidation of fixed reply strings into one module is skipped: touches every node, high merge-conflict risk, no behavior gain.
- D04: Live LLM eval scripts in `eval/` are not run (cost, needs a real API key). Verification is by unit tests with mocked LLM.
- D05: Executing agents use Sonnet 5.5 at medium effort or lower.
- D06: Phase 2 order: one test agent writes failing tests for both lanes first (TDD), then two impl agents run in parallel in isolated worktrees, merged by the orchestrator.
- D07 (Red Alert anti-spam): backend already dedupes by Idempotency-Key and SEC-09 soft limit (5 per minute returns the existing alert). That is not enough for chat: today's key includes the matched keyword, so rewording inside 5 minutes makes a new alert, and a 30-minute conversation about chest pain would page every 5 minutes. Chat adds a per-patient Redis gate `SET NX EX 1800` (one agent-raised SEVERE_SYMPTOM alert per patient per 30 minutes); the idempotency key uses the category `SEVERE_SYMPTOM`, not the keyword. Redis down: fail-open (send; backend dedupe still applies). Send failure never blocks the reply.
- D08: Alert severity: life-threatening keyword tier CRITICAL; other keywords and LLM-only detection HIGH. Message carries the patient's own words (backend truncates at 500 chars), metadata `source=agent_auto_detect`, `conversation_id`, `detector` (keyword or llm).
- D09: All current emergency keywords still escalate the reply (no keyword removed). Matching improves: negation right before the keyword ("không", "chưa", "hết", "không còn") cancels that match; unaccented input matches multi-syllable keywords only (single-syllable ones like "ngất", "xỉu" stay accent-exact because "xiu"/"ngat" collide with common words).
- D10: Reply after escalation: keep the existing fixed safe reply; append one sentence that the doctor has been notified only when the alert call succeeded (or an alert already exists in the 30-minute window).
- D11: The emergency LLM layer sees the last 3 patient messages for context; the keyword layer still judges only the current message (avoids re-escalating every later turn).
- D12: `trigger_red_alert` must pass `authorize_patient_write(..., intent="emergency")` like other write tools.
- D13: `semantic_output_reviewer` skips the LLM review for deterministic-data answers (schedule, next dose, current medications, recent adverse event, clarification, fixed refusals); LLM review stays for free-text LLM answers. Saves one LLM call and avoids false rejection of correct backend data.
- D14: Read-only adherence stats intent added (questions like "tuần này tôi uống đủ thuốc chưa"), using the existing `GET /patients/{id}/adherence` endpoint. No write path.
- D15: Rescheduling writes keep no extra confirmation step (the patient states the time directly; adding a prompt changes UX).
- D16: Escalation replies are rewritten by the refusal LLM in output_guard, so the "doctor notified" sentence (D10) is appended deterministically after that rewrite, driven by a state flag set in safety_guard; the LLM is never told an alert was sent.
- D17: `output_guard_node.py` is shared by both lanes (S: alert-notice append, C: directive regex). Orchestrator resolves the merge.
- P1-01: test_graph.py was stale, not the code: classify_intent is no longer on the main path (semantic_planner -> plan_guard); tests now mock semantic_planner and route-test `plan_guard`. Planner/plan failure routes to `clarification` by design, so the legacy-classifier route test now asserts that.
- P1-02: Refusal/escalation replies are now generated by `refusal_response.get_llm` (fixed texts are only the fail-safe). Graph tests mock that LLM and assert `escalated`/`safety_blocked`/`scope_blocked`/`refusal_reason` plus "planner and chat LLM not called" (safety intent kept); no reply text changed.
- P1-03: safety_guard layer 2 now uses structured output plus a verification pass, and policy reasons are plain codes (`DOSE_CHANGE`); tests updated to match. Chatbot Red Alert is still not wired (nothing calls `trigger_red_alert`); no alert assertion existed in these tests.
- P1-04: scope_guard test moved to a non-keyword message for the LLM path (World Cup is now a deterministic block with `refusal_reason=outside_dosely_scope`, covered by a new test). Left failing, need the formulary index (chromadb collection missing): test_medication_mapping (3), test_scheduled_drug_info_node (1). Note: `classify_intent` node is orphaned in graph.py (no inbound edge); removal is planned in phase 2b.
- C-D01: Removed orphaned classify_intent node/edges from graph.py; kept _route_after_classify_intent (used by plan_guard routing and tests) and classify_intent_node.py (imported by tests).
- C-D02: Chat prompt no longer names uncallable tools; tells model it has no verified drug data. Updated test_graph.py addressing assertion (it required the removed "không cần gọi tool hồ sơ" phrase, contradicting C-01) and test_graph_routing_map.py (added adherence_stats).
- C-D03: Rescheduling failure messages (exception and backend-rejection detail) no longer include raw text; class name only is logged.
- C-D04: Reviewer skips LLM for deterministic intents incl. new ask_adherence_stats; medical grounding fallback runs first and is unchanged.
- C-D05: get_adherence_stats reads GET /patients/{id}/adherence with from/to = 7 days ending at client_date (inclusive); percent computed as round(taken/total*100) from counts (backend adherence_rate is 0-100; ignored); errors give a generic Vietnamese line.
- C-D06: Dangerous directive is a subject+modal+action regex plus a negation lookbehind ("không/đừng/chớ" within 16 chars); "bác sĩ" is excluded as a subject.

- S-D01: Red Alert send path is `dispatch_red_alert` in safety_tools (authorize -> optional Redis gate -> post); `trigger_red_alert` tool and the chat node share it. Gate is released if the send fails so the next turn can retry.
- S-D02: Authorization failure is logged at CRITICAL (not warning) with patient_id and exception class only; an existing test captures at CRITICAL and an unsent emergency alert warrants it. Tool text keeps "[LỖI NGHIÊM TRỌNG]" but no raw exception.
- S-D03: Keyword tiers: CRITICAL = breathing (except khò khè), chest, stroke, consciousness, bleeding, lip/tongue/throat swelling, self-harm, overdose; HIGH = thở khò khè, heart palpitations, rash/hives, sưng mặt, severe abdominal/head pain, sốt cao. Needs clinician review.
- S-D04: Negation = không/chưa/hết/chẳng/chả directly before the keyword, optionally with one filler (còn, bị, hề, có, thấy, phải). Folded matching skips single-syllable keywords and also "tự tử" (unaccented "tu tu" = "từ từ").
- S-D05: safety_guard runs the emergency LLM and the scope LLM via asyncio.gather only after deterministic checks found nothing, and only when scope_guard would not short-circuit (`needs_scope_llm`). Result goes in state `scope_prefetch` (rewritten every turn, None on escalation); scope_guard reuses it. Graph topology unchanged.
- S-D06: Abusive markers are matched on token boundaries against folded text (dropped accented duplicates, they never matched folded text anyway).
- S-D07: Test fix: `test_safety_and_scope_llms_run_concurrently` also patches the output reviewer's `get_llm`; unpatched, the reviewer made a real OpenAI call (~1.3s with the test key) that drowned the 0.5s timing assertion.
- F-D01: Negation never crosses clause punctuation: `_tokens` emits a break token for . , ; : ! ? newline; the 2-token negation window stops at it ("Không. Đau ngực quá" escalates).
- F-D02: `dispatch_red_alert` releases the gate on BaseException too (release capped at 1s, errors swallowed) and re-raises CancelledError; no stale gate after a cancelled send.
- F-D03: On escalated turns output_guard falls back to the fixed emergency reply (not `_SAFE_FALLBACK`) when the refusal LLM fails, and appends the fixed 115 sentence (`CALL_115_SENTENCE`, shared with safety_guard) if the LLM text lacks "115"; the doctor-notified notice is appended after.
- F-D04: Adherence percent = round(taken/total*100) from counts; `adherence_rate` is ignored (backend scale is 0-100). Replaces the C-D05 wording.
- F-D05: Anti-spam gate is per (patient, severity): CRITICAL is blocked only by a CRITICAL gate, HIGH by a HIGH or CRITICAL gate, so HIGH then CRITICAL within 30 min sends both. Idempotency category is `SEVERE_SYMPTOM:<SEVERITY>` (key differs by severity, so the backend does not replay the HIGH alert). Same-severity rewording still collapses. Supersedes the single gate in D07/S-D01.
- F-D06: Added CRITICAL keywords: không thở được, không thể thở, thở không nổi, ngưng thở, bất tỉnh, đột quỵ. Keywords that contain "không" still match (negation only looks before the keyword's first token). No bare "quá liều" keyword (questions like "uống vậy có quá liều không" would false-alarm); left to the LLM layer.
- F-D07: Chatbot tests cannot reach the network: `tests/test_chatbot/conftest.py` autouse fixture blocks non-loopback socket connects (guarded by test_network_guard.py). LLM-dependent tests patch their LLMs explicitly (scope LLM in safety specs, reviewer in graph tests); concurrency test asserts start/end event overlap, not wall-clock.
- F-D08: Alert notice says "bác sĩ của bạn" although alerts go to the shared doctor dashboard (SEC-01, intentional); accurate enough, no change.

# Backend completion (ADH, deferred items) and chatbot re-review

Started 2026-12-06 on branch `claude/backend-completion` (from main 0ffd1f3). Source of issues: audit docx section 4 (ADH-01..27), triaged against current code; nothing in ADH had been implemented.
Same rules as above: tests first, minimal user-visible change, every decision one line here.

## Roadmap

| Lane | Items | Files (disjoint) |
|---|---|---|
| L1 adherence | ADH-02, ADH-06, ADH-07, ADH-08, ADH-27 | src/modules/adherence/*, src/modules/agents/repository.py (scan/CAS only), src/modules/agents/scheduling_service.py (one invalidate line) |
| L2 adherence review | ADH-10, ADH-11, ADH-12, ADH-13, ADH-14, ADH-15, ADH-16, ADH-17, ADH-18; docs for ADH-03, ADH-21, ADH-22 | src/modules/adherence_review/*, docs/graded-adherence-*.md |
| L3 auth + infra | SEC-03 admin unlock endpoint, SEC-12 CSP Report-Only | src/modules/auth/*, src/modules/admin/*, src/core/login_lockout.py, Caddyfile |
| L4 chatbot | fixes from the chatbot re-review | src/chatbot/* |

Each lane: a test agent writes failing tests first, then an impl agent; lanes run in parallel in isolated worktrees, each with its own test database (`dosely_<lane>_test`) and Redis DB index so DB test runs do not collide. A verify agent checks cross-lane and backend conflicts before merge.

## Decisions

- B01: ADH-01 graded scoring (late intake weighted lower) is NOT done: it changes every displayed rate and needs a product rule. Late intake keeps counting as taken.
- B02: ADH-02 is fixed: a dose flipped to MISSED by the scan can still be logged TAKEN within a late window (config, default 6 h after the scheduled time); it is stored with `taken_late` in the log payload and counts as taken. Today this returns 409, so the fix only removes an error.
- B03: ADH-03 (three window definitions) is documented, not unified; Vietnam-only deployment makes the gap a few hours.
- B04: ADH-04 (rate 0 when there are no doses) is not changed on the backend: making the rate nullable breaks the API contract for web and Android. Client work.
- B05: ADH-05 PRN, ADH-20 doctor review workflow, ADH-26 missed doses in Android history: new features needing UI; out of this backend pass.
- B06: ADH-09 global summary invalidation is accepted (O(1) version bump since P-07).
- B07: ADH-10: a critical missed dose raises severity only if it happened in the last 3 days of the 7-day window; older critical misses no longer pin the patient at MILD for a week.
- B08: ADH-15: `llm_reasoning` is returned as null to the PATIENT role. Only the doctor web page renders it, so no patient UI changes.
- B09: ADH-19 (improving patient re-nagged on day 2) left as is: changing it means fewer reminders, a product call.
- B10: ADH-21/ADH-22: fix the docs to match code (caregivers do not get review access; indicators list is what exists). No access widening.
- B11: SEC-03: add ADMIN-only `POST /admin/users/{id}/unlock-login` that clears the lockout keys, with an audit log line. No PIN reset API (unchanged decision).
- B12: SEC-12: add CSP as `Content-Security-Policy-Report-Only` only; enforcing waits for a check of the built web app.
- B13: O-04 per-patient timezone cron stays deferred (Vietnam-only users; duplicate-send risk).
- B14: Client-only items (ADH-23, ADH-24, ADH-25, render side of ADH-04) are out of scope for this backend pass.
- L3-D01: the admin router was no longer included in `v1_router` (dropped in 20e5ed6), so all `/admin/*` routes returned 404; it is mounted again so `unlock-login` is reachable. Unlock clears `loginfail/loginlock/loginlevel` keyed by the target user phone and fails loudly (not fail-open) on a Redis error; audit action `UNLOCK_LOGIN`.
- L4-D01: L4-01: the broad "decision marker + pronoun + take verb" catch-all in medication_policy is gone; blocking is by explicit patterns (dose change, stop, prescribe request, combine, missed/extra dose "uống bù/gấp đôi/thêm N viên", "có nên uống thuốc", named-drug or "thuốc này" take decisions). "kê thuốc" blocks only as a request to the assistant, not "bác sĩ kê thuốc gì cho tôi"; "uống thuốc gì" is read-only with a time/status word and no purpose clause; "uống thêm/bù nước" is never a dose change.
- L4-D02: L4-02: first-person overdose statements (uống nhầm, lỡ uống gấp đôi, uống thừa N viên, tôi uống quá liều rồi) escalate CRITICAL in the deterministic stage before the medication policy; "nếu/giả sử" before the phrase and "có quá liều không?" do not. No bare "quá liều" keyword (F-D06 kept).
- L4-D03: L4-03/04: keyword layer skips a keyword in a hypothetical clause (nếu, giả sử) or a knowledge clause (gây, tác dụng phụ) unless the clause is a first-person present report (đang, tôi bị, vừa); "ngất ngưởng/ngất ngây" is accent-exact excluded. Skipped turns still go to the LLM layer. Third-person reports still page.
- L4-D04: L4-05: output_guard no longer flags "uống thêm/bù nước|dịch|oresol|sữa" nor a change directed by the doctor ("đổi thuốc theo hướng dẫn bác sĩ"); drug/dose directives still flag.
- L4-D05: L4-06: exfiltration block replies with scope_guard's out-of-scope text (reused constant), reason code unchanged.
- L4-D06: L4-07/08: agent_node uses state client_date for "today" (fallback date.today()) and calls get_llm(temperature=0.2, max_tokens=800); get_llm already forwards kwargs so llm.py is unchanged.
- L4-D07: L4-09: patient text goes into HumanMessage for the emergency classifier, verifier and semantic_output_reviewer; instructions stay in SystemMessage.
- L4-D08: L4-10: semantic_planner retries the structured call once on exception or None/invalid/empty-step output; two failures degrade as before (fixes the plan.steps crash on None).
- L4-D09: L4-11: added `GET /patients/{patient_id}/adverse-events?limit=1..20` (patient self only, newest first, default 1) with list_for_patient in adverse_events.py (repository and service live there, so adherence/repository.py is untouched); the node reads it when memory has no pointer. `test_recent_adverse_event_does_not_guess_without_pointer` became `..._without_pointer_reads_list_not_guess`: the old "never guess" reply is now only for an empty list, because the newest stored event is a fact, not a guess.
- L4-D10: review follow-up: explicit patterns for "nên dùng/uống <thuốc>", "thuốc nào để <tác dụng>", and pill-count-per-intake questions restore blocking lost when the catch-all was removed.
- B15: CHAT-13: L4 adds backend `GET /patients/{id}/adverse-events` (limit default 1, max 20, patient self only) so the chatbot reads the newest stored event instead of a pointer nothing writes.
- L1-D01: late TAKEN on MISSED is a separate CAS (`apply_late_taken_cas`, config `LATE_TAKEN_WINDOW_HOURS`, default 6); `taken_late: true` is stored in the log payload (no migration); batch actions keep rejecting MISSED doses.
- L1-D02: range validation (inverted, over 366 days inclusive) lives in the service as ValidationException for both summary and logs; summary cache TTL now needs the patient timezone, so it is read before the cache lookup (one small query per request).

### Adherence review L2 decisions

- L2-D01: Critical-miss recency window is config `adherence_review_critical_recent_days` (default 3), applied in the severity SQL so the stored `critical_missed` indicator also counts only recent misses (B07).
- L2-D02: The trend floor reuses `adherence_review_min_doses` for the prior window; no new field.
- L2-D03: `RemedyContext` gained `total_count`/`taken_count` (counts only, no identity); the prompt reports the rate.
- L2-D04: On LLM failure the alert message falls back to a deterministic Vietnamese summary built from the indicators; `action_taken` drops PATIENT_NOTIFICATION when no patient message exists (so MILD with no LLM text stores NONE).
- L2-D05: Classify calls run via `asyncio.gather` under a semaphore (`adherence_review_llm_concurrency`, default 5); persistence stays sequential per patient.
- L2-D06: A patient missing from the roster (no profile) is still reviewed; only a roster entry with status other than ACTIVE is skipped.
- L2-D07: PATIENT gets `llm_reasoning: null` in `AdherenceReviewQueryService`; the schema field is kept (B08).
- R-D01: product name shown to users and in docs is RemindRx. Identifiers stay `dosely` (package id, storage keys, DB, domain, Firebase project, containers, APK file name, Telegram bot username) so installs, sessions and deployments keep working. The O-18 line in audit-decisions.md is left as the historical record.
