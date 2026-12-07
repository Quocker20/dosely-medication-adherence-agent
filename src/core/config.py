from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # App Config
    app_name: str = "RemindRx API"
    app_env: Literal["development", "production", "test"] = "development"
    app_port: int = Field(default=8000, ge=1, le=65535)
    app_host: str = "0.0.0.0"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    cors_origins: str = "http://localhost:3000,http://localhost:5173"
    # Explicit local-only chatbot test surface. It is disabled by default and
    # the endpoint additionally rejects every non-loopback client.
    enable_local_chat_test: bool = False
    dev_chat_patient_id: str = ""

    # Android sideload release metadata. The API exposes only the current
    # release description and derives its download URL from the local static
    # /downloads mount; it never accepts a publisher-controlled external URL.
    android_latest_version_code: int = Field(default=9, ge=1)
    android_latest_version_name: str = "1.7.0"
    android_latest_apk_filename: str = "dosely-1.7.0.apk"
    # Public HTTPS origin the APK is downloaded from (SEC-11). Configured, never
    # derived from the request's Host header, so a spoofed Host cannot redirect
    # clients to an attacker's APK. The default is the production domain served
    # by the Caddyfile; override per deployment.
    android_download_base_url: str = "https://dosely.duckdns.org"

    # PostgreSQL Database
    # Defaults are the host-side view (pytest/alembic/uvicorn run on the
    # developer's machine); docker-compose overrides them with the in-network
    # hostnames for the backend and worker containers.
    postgres_user: str
    postgres_password: str
    postgres_db: str
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    database_url: str
    # SQLAlchemy statement logging. Off by default and independent of app_env:
    # echoed SQL carries bound parameters (PHI) into the logs (SEC-06/SEC-17).
    sql_echo: bool = False
    # P-05: main engine pool. Defaults suit a Supabase session pooler / direct
    # Postgres. Recycle below the pooler's idle-connection timeout.
    db_pool_size: int = Field(default=5, ge=1, le=100)
    db_max_overflow: int = Field(default=10, ge=0, le=100)
    db_pool_recycle_seconds: int = Field(default=1800, ge=-1)
    db_pool_timeout_seconds: int = Field(default=30, ge=1)
    # Set true when DATABASE_URL goes through a pgbouncer *transaction* pooler
    # (Supabase port 6543): asyncpg's prepared statement cache breaks there.
    db_disable_statement_cache: bool = False

    # Redis Cache & Message Broker
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_url: str

    # Read-through response cache (src/core/cache.py). Keyed under
    # cache_key_prefix so it never collides with DASHBOARD_EVENTS_CHANNEL or
    # any future Redis use on the same instance.
    cache_enabled: bool = True
    cache_key_prefix: str = "dosely:cache"
    # Medication catalog: no PHI, admin-seeded, changes rarely.
    cache_ttl_medications_seconds: int = Field(default=3600, ge=0, le=86400)
    # Doctor dashboard aggregates: WS /ws/dashboard pushes deltas, so a short
    # TTL is enough to absorb roster/detail read load without the portal
    # looking stale between events.
    cache_ttl_dashboard_seconds: int = Field(default=45, ge=0, le=3600)
    # Adherence summary for a range that still includes today (counts can
    # still change).
    cache_ttl_adherence_current_seconds: int = Field(default=60, ge=0, le=3600)
    # Adherence summary for a range that ended before today — the underlying
    # logs are append-only and the range is closed, so this is immutable.
    cache_ttl_adherence_historical_seconds: int = Field(default=86400, ge=0, le=604800)
    # Chat conversation history list and detail.
    cache_ttl_chat_seconds: int = Field(default=60, ge=0, le=3600)

    # Celery Task Queue
    celery_broker_url: str
    celery_result_backend: str

    # JWT Security
    jwt_secret_key: str = Field(min_length=32)
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 30
    refresh_token_expire_days: int = 7

    # Firebase
    firebase_service_account_key_path: str = "firebase-adminsdk.json"

    # LLM
    openai_api_key: str = ""
    openai_base_url: str | None = None
    model_name: str = "gpt-4o-mini"
    llm_temperature: float = Field(default=0.7, ge=0.0, le=2.0)

    # Speech (STT/TTS) — src/chatbot/clients/speech.py
    # POST /chat/voice upload cap (SEC-08). Caddy's request_body max_size must stay
    # a little above this so the proxy never rejects what the app would accept.
    voice_max_upload_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=100 * 1024 * 1024)
    stt_model: str = "whisper-1"
    tts_model: str = "tts-1"
    tts_voice: str = "alloy"

    # Backend HTTP client cho agent tools — src/chatbot/clients/backend_client.py
    api_base_url: str = "http://localhost:8000/api/v1"
    # Fallback identity chỉ dùng ngoài request (worker nền). Trong luồng chat,
    # backend_client ưu tiên token của chính người gọi — xem src/core/security.py.
    api_service_token: str = ""
    api_timeout_seconds: int = 10

    # Password Security
    password_pepper: str = Field(min_length=32)

    # RemindRx — luật lâm sàng chạy bằng code xác định (không phải LLM).
    # Xem docs/Dosely_Tong_Hop_Tai_Lieu.md mục 7.2 "Guardrails bắt buộc".
    max_frequency_per_day: int = Field(default=4, ge=1, le=12)
    max_treatment_days: int = Field(default=180, ge=1, le=3650)
    # Chỉ là fallback khi PrescriptionItem.minimum_interval_minutes để NULL —
    # tức bác sĩ cố ý không đặt ràng buộc giãn cách cho thuốc đó. Mặc định 0
    # (không ép giãn cách): đặt sàn 4h như trước làm lịch ăn sáng/ăn trưa kiểu
    # VN (7h/11h) vi phạm ngay và agent không sinh được lịch. Muốn dựng lại sàn
    # an toàn toàn hệ thống thì set MIN_DOSE_GAP_MINUTES trong env.
    min_dose_gap_minutes: int = Field(default=0, ge=0, le=1440)
    # D-01 chưa chốt (Brief "> 3" vs PRD "3") — baseline theo PRD, đổi bằng env.
    missed_dose_alert_threshold: int = Field(default=3, ge=1, le=10)
    # Missed-dose scan job (Celery Beat) — see prbm.md #1 / planner.py trigger 1.
    missed_dose_overdue_minutes: int = Field(default=60, ge=1, le=1440)
    # B02/ADH-02: a MISSED dose may still be logged TAKEN this long after its time.
    late_taken_window_hours: int = Field(default=6, ge=0, le=48)
    missed_dose_scan_interval_minutes: int = Field(default=15, ge=1, le=1440)
    # O-01: a delivery still QUEUED this long after creation lost its Celery
    # enqueue (no outbox) and is enqueued again by the due-dose scan.
    notification_requeue_after_minutes: int = Field(default=2, ge=1, le=60)
    # O-01/O-02: SENDING (or RETRYING) older than this means the worker died
    # mid-send; it is treated like QUEUED. Must exceed the send task's hard
    # time limit (P-13) so a live worker is never raced.
    notification_sending_stale_minutes: int = Field(default=10, ge=1, le=240)
    # Deliveries older than this are never re-enqueued automatically.
    notification_requeue_lookback_hours: int = Field(default=24, ge=1, le=168)
    planning_agent_timeout_ms: int = Field(default=15000, ge=1000, le=60000)
    planning_run_lease_seconds: int = Field(default=180, ge=60, le=900)
    planning_grouping_enabled: bool = False
    # SEC-19: a refresh token rotated less than this long ago may be presented
    # again (client retry after a lost response) without revoking the session.
    refresh_reuse_grace_seconds: int = Field(default=30, ge=0, le=300)
    rate_limit_enabled: bool = True
    # SEC-10: per-patient cap on LLM-backed chat turns (text + voice combined)
    # per calendar day (resets at midnight Asia/Ho_Chi_Minh), on top of the 20/minute burst limit.
    chat_daily_limit: int = Field(default=200, ge=1, le=100000)
    # Duyệt đơn xong thì Planning Agent tự sinh lịch (docs mục 8: approve phát
    # event PrescriptionApproved). Tắt cờ này thì bác sĩ phải gọi tay
    # POST /patients/{id}/schedules/generate như trước.
    prescription_autoschedule_enabled: bool = True
    # uq_agent_runs_one_running chỉ cho một run/bệnh nhân. Duyệt hai đơn liên
    # tiếp thì đơn sau phải đợi — retry cho tới khi run trước xong, vì bỏ qua
    # đồng nghĩa bệnh nhân không có lịch nhắc cho thuốc vừa được kê.
    prescription_autoschedule_retry_seconds: int = Field(default=30, ge=5, le=600)
    prescription_autoschedule_max_retries: int = Field(default=10, ge=1, le=60)
    notification_group_window_minutes: int = Field(default=30, ge=0, le=180)
    # Slice 6: rolling generation window. Bounds scheduled_doses row count for
    # open-ended prescriptions (nullable end_date) — a Beat job tops this up
    # daily rather than generating the whole treatment course up front.
    schedule_horizon_days: int = Field(default=14, ge=1, le=90)
    # Slice 8: how far back the doctor dashboard looks when computing the
    # headline adherence rate. A rolling window from "now", not calendar days,
    # so one shared bound serves every patient regardless of their timezone.
    dashboard_adherence_window_days: int = Field(default=7, ge=1, le=90)
    dashboard_recent_alerts_limit: int = Field(default=5, ge=1, le=50)
    # Nightly graded-adherence review (docs/graded-adherence-implementation.md
    # Stage 3+). A closed calendar window [D-window_days, D) in
    # adherence_review_timezone, not a rolling "now - N days" — the escalation
    # ladder compares night-over-night, so each night's window must be fixed
    # once computed rather than drifting as the day progresses.
    adherence_review_window_days: int = Field(default=7, ge=1, le=90)
    # Single deployment-wide timezone for the nightly window boundary, not
    # per-patient: per-patient boundaries would force one query per patient,
    # which is exactly the N+1 this stage's indicator queries exist to avoid.
    # Matches patient_profiles.timezone's own default and Celery's configured
    # timezone. Revisit only if the platform ships outside one timezone.
    adherence_review_timezone: str = "Asia/Ho_Chi_Minh"
    # A patient with fewer doses than this in the window has no meaningful
    # rate to judge — same reasoning as the zero-dose dashboard-band fix on
    # this branch (dashboard/repository.py adherence_band filters).
    adherence_review_min_doses: int = Field(default=5, ge=1, le=100)
    # Severity bands, aligned with the doctor dashboard's existing 50/70
    # adherence_band cutoffs (dashboard/repository.py) so the same percentage
    # reads the same tier on both screens. adherence_mild_threshold is the
    # all-clear line: at or above it, severity is NONE.
    adherence_severe_threshold: float = Field(default=50.0, ge=0, le=100)
    adherence_moderate_threshold: float = Field(default=70.0, ge=0, le=100)
    adherence_mild_threshold: float = Field(default=80.0, ge=0, le=100)
    # Week-over-week drop (current_rate - prior_rate, so this is negative)
    # at or below which severity is bumped one level regardless of the band
    # it already landed in — a fast deterioration matters even inside an
    # otherwise-tolerable band.
    adherence_trend_alarm_delta: float = Field(default=-20.0, ge=-100, le=0)
    # Escalation-ladder day breakpoints (docs/graded-adherence-implementation.md
    # Stage 4.2): three typed ints rather than one parsed CSV string, so
    # Pydantic validates them at startup instead of a bad string surfacing as
    # a runtime crash mid-scan. day5 has no upper bound in the ladder itself
    # ("day 5+") — it is the day this and every later day shares one column.
    adherence_review_escalation_day1: int = Field(default=1, ge=1, le=365)
    adherence_review_escalation_day3: int = Field(default=3, ge=1, le=365)
    adherence_review_escalation_day5: int = Field(default=5, ge=1, le=365)
    # Doctor-facing re-notification cadence once an alert/warning starts
    # firing for a patient stuck at one severity — without this, a patient
    # at SEVERE for 30 nights pages the doctor 30 times. A FRESH escalation
    # (severity just rose, or just entered this action tier) always fires
    # regardless of cooldown; see AdherenceEscalationService for the exact
    # "days since this action tier started" rule.
    adherence_review_cooldown_days: int = Field(default=3, ge=1, le=30)
    # Patient-facing notifications are throttled separately and more
    # gently — a daily nudge while MILD is tolerable in a way a daily
    # doctor page is not.
    adherence_review_patient_cooldown_days: int = Field(default=1, ge=1, le=30)
    # Stage 5 remedy-classification call. On timeout the review still
    # proceeds with the rule-decided severity/action -- only the cause
    # explanation degrades to UNCLEAR, never the alert itself.
    adherence_review_llm_timeout_seconds: int = Field(default=20, ge=1, le=120)
    # One-flag stop for the whole nightly job (Stage 6.5) -- checked at the
    # top of the task, before Phase A ever queries the database.
    adherence_review_enabled: bool = True
    # crontab hour, not a timedelta interval -- the run must land at a fixed
    # local hour every night. Default 5am: the previous day is fully closed
    # by then, and doctor alerts are waiting at shift start; midnight has no
    # advantage and lands alerts in an empty portal.
    adherence_review_run_hour: int = Field(default=5, ge=0, le=23)
    # Hard cap on LLM calls per nightly run, sorted by severity descending
    # before truncating so a loose threshold can't fan out to an unbounded
    # bill -- patients dropped by the cap still get a review row and the
    # rule-decided action, just with FALLBACK_REMEDY_ANALYSIS instead of an
    # attempted classification.
    adherence_review_max_llm_calls: int = Field(default=300, ge=0, le=10000)
    # ADH-16: classify calls run concurrently, bounded by this semaphore size.
    adherence_review_llm_concurrency: int = Field(default=5, ge=1, le=50)
    # ADH-10 (B07): a critical missed dose only raises severity when it falls
    # within the last N days of the review window.
    adherence_review_critical_recent_days: int = Field(default=3, ge=1, le=30)
    # Daytime window (local hour, [from, to)) patient-facing
    # NotificationDelivery.scheduled_at is pushed into -- a reminder about
    # missed doses must never land at 5am. Doctor alerts are not gated; a
    # WARNING sitting unread in the portal before shift start costs nothing.
    adherence_review_patient_send_from: int = Field(default=8, ge=0, le=23)
    adherence_review_patient_send_to: int = Field(default=20, ge=0, le=23)
    doctor_id: str = "dr-nguyen-van-a"
    doctor_name: str = "BS. Nguyễn Văn A"
    doctor_specialty: str = "Nội tim mạch"

    # Prescription PDF export (docs/prescription-pdf-export-plan.md). Phụ lục I,
    # TT 26/2025/TT-BYT requires clinic identity plus a handful of patient
    # fields (CCCD, address, BHYT, weight) that no table in this schema
    # stores. Values here are deliberately obvious placeholders — never a
    # validly-formatted random CCCD or a plausible facility code — so an
    # exported sheet can never pass as a real clinical document; the PDF
    # renderer also stamps a watermark on every page for the same reason.
    clinic_name: str = "Bệnh viện Đa khoa Quốc tế Viemec"
    clinic_address: str = "Số 1, Đường Gầm Cầu, Phường Bờ Đê, Hà Nội"
    clinic_phone: str = "1900 0000"
    clinic_code: str = "01-018"
    sim_patient_id_number: str = "033200000000"
    sim_patient_address: str = "Số 100, Đường Cây Tre, Phường Cây Chuối, Hà Nội"
    sim_patient_insurance_no: str = "0000000000"
    sim_patient_weight: str = "60 kg"
    sim_followup_note: str = "Tái khám theo lịch hẹn của bác sĩ."
    # Guard against an unbounded diagnosis_note/instructions Text column
    # blowing the PDF up to hundreds of pages; the renderer truncates with
    # an ellipsis past this length.
    pdf_max_free_text_chars: int = Field(default=2000, ge=100, le=20000)

    # Telegram Bot for Caregiver notifications (docs/caregiver-telegram-implementation-plan.md)
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_webhook_secret: str = ""
    telegram_bot_username: str = ""
    telegram_api_base_url: str = "https://api.telegram.org"
    caregiver_report_interval_days: int = Field(default=7, ge=1, le=30)


    @field_validator("android_download_base_url")
    @classmethod
    def _download_base_url_must_be_https(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value.startswith("https://") or len(value) <= len("https://"):
            raise ValueError("ANDROID_DOWNLOAD_BASE_URL must be an https:// URL")
        return value

    @property
    def cors_origin_list(self) -> list[str]:
        """CORS origins with surrounding whitespace stripped and blanks dropped."""
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @model_validator(mode="after")
    def _require_cors_origins_in_production(self) -> "Settings":
        if self.app_env == "production" and not self.cors_origin_list:
            raise ValueError("CORS_ORIGINS must list at least one explicit origin when APP_ENV=production")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
