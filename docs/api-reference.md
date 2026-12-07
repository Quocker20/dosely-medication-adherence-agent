# RemindRx API Documentation

Generated from the current implementation in `src/modules/*/router.py` + `schemas.py` (not from the design-time contract — this reflects what is actually coded and running).

## 1. General

- Base URL (local dev): `http://localhost:8000/api/v1`
- Content-Type: `application/json` (all endpoints below; no multipart endpoints implemented yet)
- Auth: `Authorization: Bearer <access_token>` (JWT), except `POST /auth/login`, `POST /auth/refresh`, `POST /chat`, `POST /chat/voice`
- Every response is wrapped in a single envelope:

```json
{
  "success": true,
  "code": 200,
  "message": "Success",
  "data": { },
  "errors": null
}
```

On failure, `success: false`, `data: null`, `errors` carries validation/detail info.

### Pagination envelope (`data` field for list endpoints)

```json
{
  "content": [ ],
  "page_no": 1,
  "page_size": 10,
  "total_elements": 150,
  "total_pages": 15,
  "last": false
}
```

### Common status codes

| Code | Meaning |
| --- | --- |
| 200 / 201 | Success |
| 202 | Async job accepted (agent runs) |
| 400 | Malformed / validation error |
| 401 | Missing/invalid/expired token |
| 403 | Authenticated but wrong role/scope |
| 404 | Entity not found or out-of-scope (scoped as 404, not 403) |
| 409 | Conflict (duplicate Idempotency-Key, version lock) |
| 422 | Domain rule violation (e.g. editing a non-DRAFT prescription) |
| 429 | Rate limit exceeded |
| 500 / 502 / 503 | Server / upstream failure |

---

## 2. Authentication (`/auth`) — no auth required unless noted

### POST /auth/login
Login via phone + 6-digit PIN.

Request body:
```json
{
  "phone": "<phone>",
  "password": "<6-digit PIN>"
}
```

Response `data` (`AuthTokenResponse`):
```json
{
  "access_token": "eyJhbGciOi...",
  "refresh_token": "eyJhbGciOi...",
  "token_type": "Bearer",
  "expires_in": 3600,
  "must_change_password": false,
  "need_onboarding": false,
  "user": {
    "id": "b3f1...uuid",
    "phone": "0901234567",
    "role": "PATIENT",
    "status": "ACTIVE"
  }
}
```

**Login lockout (SEC-03).** Wrong PIN and unknown phone return the same generic `401` (`"Invalid phone number or password"`), so the response never reveals whether an account exists. After **5 consecutive failures within 15 minutes** for a phone number, login for that phone is blocked with **`429`**; a repeat within 24 h escalates the block from 15 min to 1 h (1 h is the cap). A successful login resets the failure counter. The fifth failing attempt itself already returns the `429`. Body:
```json
{
  "success": false,
  "code": 429,
  "message": "Bạn đã nhập sai quá nhiều lần. Vui lòng thử lại sau 15 phút.",
  "data": null,
  "errors": { "retry_after_seconds": 900 }
}
```
`message` is Vietnamese and safe to show verbatim ("... sau X phút." below one hour, "... sau X giờ." from one hour). While locked, even the correct PIN is refused, and `retry_after_seconds` is the time left. A separate per-IP limit (5 login attempts per 60 s) still returns `429` with its own generic message. Failed logins are written to `audit_logs` (`action: LOGIN_FAILED`, never the PIN). If Redis is down the lockout (and rate limiting) fail open.

### POST /auth/change-password
Auth required. Sets `password_changed_at = now()`. Also clears `need_onboarding` for non-PATIENT roles only (DOCTOR/ADMIN/CAREGIVER) — a PATIENT's `need_onboarding` stays true until they finish onboarding via `POST /patients/me/profile` or a non-empty `PUT /patients/{id}/routine`.

Request body:
```json
{
  "current_password": "<current 6-digit PIN>",
  "new_password": "<new 6-digit PIN>"
}
```
Both fields: exactly 6 digits (`^\d{6}$`).

Response `data`: `null` (message only, e.g. `"Password changed successfully"`).

### POST /auth/refresh
Request body:
```json
{ "refresh_token": "eyJhbGciOi..." }
```
Response `data`: same shape as `AuthTokenResponse` above.

**Rotation (SEC-19).** Every refresh returns a **new** `refresh_token`; the one that was sent is revoked. The client MUST store the new refresh token from every refresh response and discard the old one. Refresh tokens belonging to one login form a family.

**Reuse detection.** Presenting an already-rotated refresh token is treated as possible theft: the whole family (that login session) is revoked and the call returns `401` (`"Refresh token reuse detected. Please log in again."`), so the user has to log in again. Exception: if the same token is presented again **within 30 s** of its rotation (`REFRESH_REUSE_GRACE_SECONDS`) — a client retrying after a lost response, or two tabs racing — the server returns `200` with a fresh pair and revokes nothing; the client should keep the newest pair it receives. Web should single-flight refreshes; Android should refresh from the OkHttp authenticator under a lock. Logout and PIN change revoke tokens without the reuse penalty (plain `401`).

### POST /auth/logout
Auth required.

Request body:
```json
{ "refresh_token": "eyJhbGciOi...", "fcm_token": "<this device's FCM token, optional>" }
```
- `refresh_token` must belong to the authenticated user (SEC-05). If it belongs to someone else the call returns `403` and nothing is revoked. An unknown/already-revoked token is a no-op `200` (logout is idempotent).
- `fcm_token` (optional, max 255 chars; SEC-20): when sent, that device token is deactivated (`user_devices.is_active = false`) for the caller, so the next person to sign in on that device does not inherit the previous user's pushes. Old clients that omit it keep working. Registering the same FCM token later with `POST /auth/device-token` still upserts it to the registering user and reactivates it.

Response `data`: `null`.

> Access tokens stay stateless (JWT, 30 min): logout/PIN change do not invalidate an already-issued access token before it expires. Known and accepted limitation (SEC-05).

---

## 3. Admin & Doctor Management (`/admin`) — role: ADMIN

### POST /admin/doctors → 201
Request body (`CreateDoctorRequest`):
```json
{
  "phone": "+84901112233",
  "name": "Dr. Nguyen Van A",
  "license_no": "VN-LIC-00123",
  "specialty": "Cardiology"
}
```

Response `data` (`CreateDoctorResponse`):
```json
{
  "doctor": {
    "user_id": "uuid",
    "phone": "+84901112233",
    "role": "DOCTOR",
    "status": "ACTIVE",
    "name": "Dr. Nguyen Van A",
    "license_no": "VN-LIC-00123",
    "specialty": "Cardiology",
    "created_at": "2026-08-14T10:00:00Z"
  },
  "temp_password": "482913"
}
```
`temp_password` is shown once — admin must relay it; doctor is forced to change PIN on first login.

### GET /admin/doctors
Query: `page` (default 1), `size` (default 10, max 100), `search` (name/phone/license_no).

Response `data`: `PageResponse<DoctorDetailResponse>` (see doctor object shape above, without `temp_password`).

### GET /admin/doctors/{doctor_id}
Path: `doctor_id: UUID`. Response `data`: `DoctorDetailResponse`.

### PUT /admin/doctors/{doctor_id}
Request body (`UpdateDoctorRequest`, all optional):
```json
{
  "name": "Dr. Nguyen Van A",
  "specialty": "Internal Medicine",
  "status": "INACTIVE"
}
```
`status` pattern: `ACTIVE|INACTIVE`. Response `data`: `DoctorDetailResponse`.

### DELETE /admin/doctors/{doctor_id}
Deactivates the account. Response `data`: `null` (message only).

### GET /admin/audit-logs
Query: `page`, `size`, `actorId` (UUID), `entityType`.

Response `data`: `PageResponse<AuditLogListResponse>`, each item:
```json
{
  "id": "uuid",
  "actor_user_id": "uuid",
  "action": "UPDATE_DOCTOR",
  "entity_type": "DOCTOR",
  "entity_id": "uuid",
  "old_values": { "status": "ACTIVE" },
  "new_values": { "status": "INACTIVE" },
  "ip_address": "127.0.0.1",
  "created_at": "2026-08-14T10:00:00Z"
}
```

---

## 4. Doctor & Patient Clinical Management

### POST /doctors/patients → 201 — role: DOCTOR
Request body (`CreatePatientByDoctorRequest`):
```json
{
  "phone": "+84907654321",
  "name": "Tran Thi B",
  "dob": "1950-05-20",
  "sex": "FEMALE",
  "timezone": "Asia/Ho_Chi_Minh",
  "emergency_note": "Penicillin allergy"
}
```
Response `data` (`CreatePatientResponse`):
```json
{
  "patient": {
    "user_id": "uuid",
    "phone": "+84907654321",
    "role": "PATIENT",
    "status": "ACTIVE",
    "name": "Tran Thi B",
    "dob": "1950-05-20",
    "sex": "FEMALE",
    "timezone": "Asia/Ho_Chi_Minh",
    "privacy_consent_status": null,
    "emergency_note": "Penicillin allergy",
    "created_at": "2026-08-14T10:00:00Z",
    "updated_at": "2026-08-14T10:00:00Z"
  },
  "temp_password": "738201"
}
```

### GET /doctors/patients — role: DOCTOR
Only returns patients the requesting doctor has prescribed for.
Query: `page` (≤1000), `size` (≤100), `search` (min length 2).
Response `data`: `PageResponse<PatientDetailResponse>`.

### GET /doctors/patients/{patient_id} — role: DOCTOR or ADMIN
Doctor sees only their own scoped patients; out-of-scope → 404. Response `data`: `PatientDetailResponse`.

### GET /medications — any authenticated role
Query: `page`, `size`, `search` (min length 2).
Response `data`: `PageResponse<MedicationDetailResponse>`, item shape:
```json
{
  "id": "uuid",
  "name": "Paracetamol 500mg",
  "composition": "Paracetamol 500mg",
  "manufacturer": "XYZ Pharma",
  "uses": "Pain relief, fever",
  "side_effects": "Nausea",
  "image_url": "https://...",
  "source_name": "DrugBank",
  "is_active": true
}
```

### GET /medications/{medication_id} — any authenticated role
Response `data`: `MedicationDetailResponse` (shape above).

---

## 5. Patient Profile, Routine & Caregiver Links (`/patients`)

### POST /patients/me/profile — role: PATIENT (self)
Self-onboarding on first login.

Request body (`PatientOnboardingRequest`):
```json
{
  "name": "Tran Thi B",
  "dob": "1950-05-20",
  "sex": "FEMALE",
  "timezone": "Asia/Ho_Chi_Minh",
  "emergency_note": "Penicillin allergy",
  "routine": {
    "wake_time": "06:30:00",
    "breakfast_time": "07:00:00",
    "lunch_time": "12:00:00",
    "dinner_time": "18:00:00",
    "sleep_time": "22:00:00"
  }
}
```
Response `data` (`PatientProfileDetailResponse`):
```json
{
  "profile": { "...": "PatientDetailResponse shape" },
  "routine": {
    "id": "uuid",
    "patient_id": "uuid",
    "wake_time": "06:30:00",
    "breakfast_time": "07:00:00",
    "lunch_time": "12:00:00",
    "dinner_time": "18:00:00",
    "sleep_time": "22:00:00",
    "updated_at": "2026-08-14T10:00:00Z"
  }
}
```

### GET /patients/{patient_id}/routine — any authenticated user
Access resolved server-side (self / doctor-prescribed / active caregiver). Response `data`: `PatientRoutineResponse` (shape above).

### PUT /patients/{patient_id}/routine — role: PATIENT (self)
Request body (`UpdateRoutineRequest`, all fields optional `HH:MM:SS`):
```json
{ "wake_time": "07:00:00", "sleep_time": "22:30:00" }
```
Response `data`: `PatientRoutineResponse`.

### POST /patients/{patient_id}/caregivers → 201 — role: PATIENT (self)
Find-or-create caregiver account by phone.

Request body (`CreateCaregiverLinkRequest`):
```json
{
  "caregiver_phone": "+84909998888",
  "relationship": "Con gái",
  "channels": ["APP_NOTIFICATION", "SMS"]
}
```
Response `data` (`CaregiverLinkDetailResponse`):
```json
{
  "id": "uuid",
  "patient_id": "uuid",
  "caregiver_user_id": "uuid",
  "relationship": "Con gái",
  "channels": ["APP_NOTIFICATION", "SMS"],
  "status": "ACTIVE",
  "created_at": "2026-08-14T10:00:00Z",
  "temp_password": "915302"
}
```
`temp_password` is only non-null when this call just created a new caregiver account.

### GET /patients/{patient_id}/caregivers — role: PATIENT (self) or ADMIN
Response `data`: `List<CaregiverLinkDetailResponse>` (not paginated).

### DELETE /patients/{patient_id}/caregivers/{caregiver_link_id} — role: PATIENT (self) or ADMIN
Hard delete. Response `data`: `{ "message": "Caregiver link removed successfully" }`.

---

## 6. Prescriptions & Prescription Items

### POST /prescriptions → 201 — role: DOCTOR
Creates a DRAFT prescription atomically with its items. Patient identified by **phone**, not a path param — find-or-create.

Request body (`CreatePrescriptionRequest`):
```json
{
  "phone": "+84907654321",
  "diagnosis_note": "Hypertension follow-up",
  "items": [
    {
      "medication_id": "uuid",
      "dose_unit": "tablet",
      "morning_dose": 1,
      "noon_dose": null,
      "evening_dose": 1,
      "bedtime_dose": null,
      "route": "ORAL",
      "meal_relation": "AFTER_MEAL",
      "minimum_interval_minutes": 480,
      "start_date": "2026-08-14",
      "end_date": "2026-09-14",
      "instructions": "Take with water"
    }
  ]
}
```
Response `data` (`CreatePrescriptionResponse`):
```json
{
  "prescription": {
    "id": "uuid",
    "patient_id": "uuid",
    "doctor_id": "uuid",
    "status": "DRAFT",
    "diagnosis_note": "Hypertension follow-up",
    "approved_at": null,
    "created_at": "2026-08-14T10:00:00Z",
    "items": [
      {
        "id": "uuid",
        "prescription_id": "uuid",
        "medication_id": "uuid",
        "display_name": "Amlodipine 5mg",
        "dose_unit": "tablet",
        "morning_dose": 1,
        "noon_dose": null,
        "evening_dose": 1,
        "bedtime_dose": null,
        "route": "ORAL",
        "meal_relation": "AFTER_MEAL",
        "minimum_interval_minutes": 480,
        "start_date": "2026-08-14",
        "end_date": "2026-09-14",
        "instructions": "Take with water",
        "created_at": "2026-08-14T10:00:00Z"
      }
    ]
  },
  "temp_password": "204981"
}
```
`temp_password` is non-null only if this call just provisioned a new patient account.

### GET /patients/{patient_id}/prescriptions — any authenticated user
Query: `status` (`DRAFT|APPROVED|CANCELLED`), `page` (≤1000), `size` (≤100).
Response `data`: `PageResponse<PrescriptionDetailResponse>`.

### GET /prescriptions/{prescription_id} — any authenticated user
Response `data`: `PrescriptionDetailResponse` (shape above).

### PUT /prescriptions/{prescription_id} — role: DOCTOR (own prescription, must be DRAFT)
Request body:
```json
{ "diagnosis_note": "Updated diagnosis text" }
```
Response `data`: `PrescriptionDetailResponse`.

### POST /prescriptions/{prescription_id}/approve — role: DOCTOR (own, must be DRAFT)
No body. Locks the prescription (`status → APPROVED`). Response `data`: `PrescriptionDetailResponse`.

### POST /prescriptions/{prescription_id}/cancel — role: DOCTOR (own, DRAFT or APPROVED)
Request body:
```json
{ "cancel_reason": "Patient reported adverse reaction" }
```
Response `data`: `PrescriptionDetailResponse` (`status: "CANCELLED"`).

### POST /prescriptions/{prescription_id}/items → 201 — role: DOCTOR (own, prescription must be DRAFT)
Request body (`CreatePrescriptionItemRequest` — same shape as one item above, `medication_id` required; `display_name` is server-derived, not client input).
Response `data`: `PrescriptionItemDetailResponse`.
422 if prescription is no longer DRAFT.

### PUT /prescriptions/{prescription_id}/items/{item_id} — role: DOCTOR (own, DRAFT only)
Request body: same shape as `CreatePrescriptionItemRequest`.
Response `data`: `PrescriptionItemDetailResponse`.

### DELETE /prescriptions/{prescription_id}/items/{item_id} — role: DOCTOR (own, DRAFT only)
Hard delete. Response `data`: `{ "message": "Prescription item removed successfully" }`.

---

## 7. Schedules & AI Agents

### POST /patients/{patient_id}/schedules/generate → 202 — role: DOCTOR (scoped)
Triggers the async Planning Agent (Celery worker).

Request body (`GenerateScheduleRequest`):
```json
{ "reason": "New prescription approved" }
```
Response `data` (`AgentRunAsyncResponse`):
```json
{
  "agent_run_id": "uuid",
  "status": "PENDING",
  "message": "Schedule generation started"
}
```

### GET /patients/{patient_id}/schedules — role: PATIENT/DOCTOR/CAREGIVER
Query: `date` (defaults to today, local calendar date).
Response `data` (`ActiveScheduleResponse`):
```json
{
  "patient_id": "uuid",
  "date": "2026-08-14",
  "doses": [
    {
      "scheduled_dose_id": "uuid",
      "medication_name": "Amlodipine 5mg",
      "current_scheduled_at": "2026-08-14T07:00:00+07:00",
      "status": "PENDING",
      "snooze_count": 0
    }
  ]
}
```

### POST /patients/{patient_id}/schedules/reschedule → 202 — role: PATIENT (self)
Wipes future PENDING doses and regenerates from the current routine. Use this for "my
routine changed going forward" — for a same-day, single-anchor deviation, prefer
`POST .../routine-overrides` below (only the affected dose slot(s) move, not the whole
day).

Request body (`RescheduleRequest`):
```json
{ "reason": "Changed sleep schedule" }
```
Response `data`: `AgentRunAsyncResponse` (shape above).

### POST /patients/{patient_id}/routine-overrides → 202 — role: PATIENT (self)
Reports a same-day deviation for exactly one routine anchor (`breakfast`/`lunch`/`dinner`/
`sleep`). Only the dose slot(s) anchored to it move, and only for today — `override_date`
must equal the patient's own local today or the request is rejected (422); a hard-constraint
conflict (e.g. min inter-dose gap) still surfaces as `NEEDS_REVIEW` via
`GET /agent-runs/{id}` like any other reschedule, leaving the active schedule untouched.

Request body (`ReportRoutineDeviationRequest`):
```json
{
  "override_date": "2026-08-30",
  "anchor": "dinner",
  "overridden_time": "20:30",
  "source": "CHAT",
  "reason": "Bệnh nhân báo ăn tối muộn hôm nay"
}
```
Response `data`: `AgentRunAsyncResponse` (shape above).

### GET /patients/{patient_id}/routine-overrides/recent — role: PATIENT (self)
Read-only history of this patient's most recent reported overrides for one anchor — used
to phrase a smarter chatbot clarifying question when a deviation is reported without a
concrete time; never applies a time on its own.

Query: `anchor` (required, one of `breakfast`/`lunch`/`dinner`/`sleep`), `limit` (default 5, max 20).

Response `data` (`List[RecentRoutineOverrideResponse]`):
```json
[
  { "override_date": "2026-08-23", "overridden_time": "20:00:00" }
]
```

### GET /agent-runs/{agent_run_id} — role: PATIENT/DOCTOR/ADMIN
Response `data` (`AgentRunStatusResponse`):
```json
{
  "id": "uuid",
  "agent_type": "PLANNING",
  "patient_id": "uuid",
  "prescription_id": "uuid",
  "trigger_type": "DOCTOR_APPROVAL",
  "graph_version": "v1",
  "status": "SUCCEEDED",
  "latency_ms": 842,
  "error_code": null,
  "generated_dose_count": 28,
  "created_at": "2026-08-14T10:00:00Z"
}
```

---

## 8. Patient Chat AI (`/chat`) — no auth required (patient_id passed explicitly)

> Newest addition — voice/text conversational agent (LangGraph), wired to the same agent tools as dose actions / SOS.

### Chat rate limits (SEC-10)
`POST /chat` and `POST /chat/voice` share two per-user limits: 20 requests/minute and **200 requests per calendar day, reset at midnight Asia/Ho_Chi_Minh** (`CHAT_DAILY_LIMIT`, text + voice combined). Exceeding either returns `429`; `errors.retry_after_seconds` is the time left in the window (for the daily limit: seconds until the next Vietnam midnight). The daily-limit body is
```json
{
  "success": false,
  "code": 429,
  "message": "Bạn đã dùng hết lượt hỏi trợ lý hôm nay, vui lòng quay lại vào ngày mai.",
  "data": null,
  "errors": { "retry_after_seconds": 54321 }
}
```
Its `message` can be shown to the patient directly; the per-minute `429` carries a generic English message — clients should show their own "slow down" text for it.

### POST /chat
Text chat with the AI agent.

Request body (`ChatRequest`):
```json
{
  "message": "Tôi vừa uống thuốc huyết áp rồi",
  "patient_id": "uuid-or-id-string"
}
```
`message`: 1–5000 chars.

Response body (`ChatResponse`, **not** wrapped in the `APIResponse` envelope — returned directly):
```json
{ "response": "Đã ghi nhận bạn uống thuốc lúc 07:05. Cảm ơn bạn!" }
```
500 on internal agent failure (`detail: <error string>`).

### POST /chat/voice
Voice chat: audio in, transcript + text + optional TTS audio out.

Request: `multipart/form-data`
| Field | Type | Notes |
| --- | --- | --- |
| `patient_id` | string (form field) | required |
| `audio` | file | required, e.g. `.webm`/`.wav` |

Response body (`VoiceChatResponse`, returned directly, not envelope-wrapped):
```json
{
  "transcript": "Tôi vừa uống thuốc huyết áp rồi",
  "response": "Đã ghi nhận bạn uống thuốc lúc 07:05. Cảm ơn bạn!",
  "audio_base64": "SUQzBAAAAAAAI1RTU0U..."
}
```
`audio_base64` is `null` if TTS synthesis fails (fail-open — text response still returned).

Errors:
- `422` — empty/undetected transcript (`"Không nhận được nội dung giọng nói, vui lòng nói lại."`)
- `502` — upstream speech service (STT) failure
- `500` — internal agent failure

---

## 9. Adherence Logging & Safety Alerts

### POST /scheduled-doses/{scheduled_dose_id}/actions → 201 — role: PATIENT (own dose)
Header: `Idempotency-Key` (required — a retried request replays the original result instead of double-logging).

Request body (`RecordDoseActionRequest`):
```json
{
  "action": "TAKEN",
  "action_source": "PATIENT_MOBILE_APP",
  "payload": {}
}
```
`action`: `TAKEN | SNOOZE | SKIPPED`.

Response `data` (`AdherenceLogDetailResponse`):
```json
{
  "id": "uuid",
  "scheduled_dose_id": "uuid",
  "patient_id": "uuid",
  "action": "TAKEN",
  "performed_at": "2026-08-14T07:05:00+07:00",
  "action_source": "PATIENT_MOBILE_APP",
  "payload": {},
  "idempotency_key": "6f2a1c3e-..."
}
```
409 on a duplicate `Idempotency-Key` used with a conflicting body.

### GET /patients/{patient_id}/adherence — role: PATIENT/DOCTOR/CAREGIVER
Query: `from`, `to` (dates, required).
Response `data` (`AdherenceSummaryResponse`):
```json
{
  "patient_id": "uuid",
  "from_date": "2026-08-01",
  "to_date": "2026-08-14",
  "adherence_rate": 0.92,
  "total_doses": 84,
  "taken_doses": 77,
  "skipped_doses": 4,
  "missed_doses": 3
}
```

### GET /patients/{patient_id}/adherence/logs — role: PATIENT/DOCTOR/CAREGIVER
Query: `from`, `to` (required), `page` (≤1000), `size` (≤100).
Response `data`: `PageResponse<AdherenceLogDetailResponse>`.

### POST /patients/{patient_id}/health-surveys → 201 — role: PATIENT (self)
A `SEVERE` symptom auto-raises a safety Alert in the same transaction. A non-empty
`routine_deviations` entry is forwarded to the same `report_routine_deviation` service
used by `POST .../routine-overrides` above (one shared code path for both channels); if
`survey_date` isn't today the override is silently skipped (fail-open) but the survey
itself still saves.

Request body (`SubmitHealthSurveyRequest`):
```json
{
  "survey_date": "2026-08-14",
  "answers_json": { "sleep_quality": "good", "appetite": "normal" },
  "symptoms": [
    { "symptom_code": "DIZZINESS", "severity": "MODERATE", "description": "Sáng dậy hơi choáng" }
  ],
  "routine_deviations": [
    { "anchor": "dinner", "overridden_time": "20:30", "reason": "Ăn tối muộn hôm nay" }
  ]
}
```
`severity`: `MILD | MODERATE | SEVERE`. `anchor`: `breakfast | lunch | dinner | sleep`.

Response `data` (`HealthSurveyDetailResponse`):
```json
{
  "id": "uuid",
  "patient_id": "uuid",
  "survey_date": "2026-08-14",
  "status": "SUBMITTED",
  "submitted_at": "2026-08-14T10:00:00Z"
}
```

### POST /patients/{patient_id}/sos → 201 — role: PATIENT (self)
Header: `Idempotency-Key` (required — prevents a retried tap from paging a doctor twice).

Request body (`TriggerSosRequest`):
```json
{
  "message": "Chóng mặt nặng, cần trợ giúp",
  "metadata": { "lat": 10.762622, "lng": 106.660172 }
}
```
Limits (SEC-09):
- `message`: longer than 500 characters is **truncated** to 500 (ending in `…`), never rejected — the agent builds it from reason + evidence and a genuine alert must not be refused.
- `metadata`: JSON-serialized size at most **4096 bytes**, otherwise `422`. The agent sends about 40 bytes; its evidence text travels in `message`.
- Soft rate limit: if the patient already raised **5 alerts in the last 60 s**, a further call does **not** create another alert and does **not** error — it returns `201` with the most recent open (or acknowledged) alert, as if it were the new one. An `Idempotency-Key` replay always returns that key's own alert.

Response `data` (`AlertDetailResponse`):
```json
{
  "id": "uuid",
  "patient_id": "uuid",
  "assigned_doctor_id": null,
  "triggered_by_type": "PATIENT",
  "alert_type": "SOS",
  "severity": "CRITICAL",
  "status": "OPEN",
  "message": "Chóng mặt nặng, cần trợ giúp",
  "created_at": "2026-08-14T10:00:00Z"
}
```

### GET /alerts — role: DOCTOR/ADMIN
Query: `status` (`OPEN|ACKNOWLEDGED|RESOLVED`), `patientId` (UUID), `page` (≤1000), `size` (≤100).
Response `data`: `PageResponse<AlertDetailResponse>`.

### POST /alerts/{alert_id}/acknowledge — role: DOCTOR
No body. Assigns the acknowledging doctor. Response `data`: `AlertDetailResponse` (`status: "ACKNOWLEDGED"`).

### POST /alerts/{alert_id}/resolve — role: DOCTOR
Request body (`resolution_note`: 1-1000 chars, else `422`):
```json
{ "resolution_note": "Contacted patient by phone, stable now." }
```
Response `data`: `AlertDetailResponse` (`status: "RESOLVED"`).

---

## 10. Not yet implemented

The design contract (`docs/api-contract.md`, Slice 8) also specifies OCR/RAG/dashboard-realtime endpoints — no corresponding module (`ocr`, `dashboard`) exists in `src/modules/` yet:

- `POST /patients/{patient_id}/drug-label-ocr`
- `GET /ocr-jobs/{ocr_job_id}`
- `GET /dashboard/patients`
- `GET /dashboard/patients/{patient_id}`
- `STREAM /ws/dashboard/events` (not a separate route; the events are the `/ws/dashboard` frames)

---

## 10a. WebSocket feeds (`/ws/dashboard`, `/ws/patient`) — protocol (SEC-07, P-04)

Both sockets are at the app root (not under `/api/v1`). **The access token is no longer accepted in the query string** (`?token=` is ignored; a client that sends nothing else is disconnected). Authentication is the first message:

1. Connect to `/ws/dashboard` (DOCTOR/ADMIN) or `/ws/patient` (PATIENT) with no query string.
2. Within **5 seconds** send one text frame: `{"type": "auth", "token": "<access_token>"}`.
3. On success the server replies `{"type": "auth_ok", "expires_in": <seconds until the token expires>}` and then streams event frames (unchanged `WebSocketEventStream` envelope: `event_type`, `timestamp`, `data`). Event frames have `event_type`; control frames have `type` — clients must tolerate both.
4. Failure closes the socket:
   | Code | Meaning | Client action |
   | --- | --- | --- |
   | `4401` | missing/invalid/expired token, wrong token type, non-JSON first frame, auth timeout, or token expired mid-session | refresh the access token, reconnect, send `auth` again |
   | `4403` | token is valid but the role may not use this feed, or a re-auth frame carried a different user | do not retry with the same identity |
   | `1009` | client frame larger than 8192 characters | fix the client |
5. The server closes with `4401` when the access token expires. To avoid a reconnect, send a new `{"type": "auth", "token": "<new access token of the SAME user>"}` before expiry; the server answers with another `auth_ok`.
6. Optional keep-alive: `{"type": "ping"}` is answered with `{"type": "pong"}`.

The DOCTOR scope check (prescription relationship) now opens a short database session per event instead of holding one for the socket's lifetime, so idle sockets no longer pin pool connections.

---

## 11. Known deviations from `docs/api-contract.md`

- `POST /prescriptions` uses `phone` in the request body (find-or-create) instead of a `patient_id` path param.
- `POST/GET/DELETE /patients/{patient_id}/caregivers` are DOCTOR-excluded (patient/admin only) — caregiver management is kept out of doctor scope.
- `CreatePatientResponse` / `CreatePrescriptionResponse` / `CaregiverLinkDetailResponse` all carry a one-time `temp_password` field not listed in the original contract, needed because these flows can provision a login-capable account inline.
