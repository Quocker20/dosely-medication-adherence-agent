import { useEffect, useState } from "react";

import { ApiError, api } from "../../api";
import { loginRateLimit } from "../../api/rateLimit";
import PinDotInput from "./PinDotInput";
import { delay, MIN_STEP_DELAY_MS } from "./delay";
import { cleanPhoneNumber } from "./phone";
import { sessionFromTokens, setSession } from "../../session";
import type { AuthTokenResponse } from "../../types";

type Step = "phone" | "pin" | "changePin";

interface Props {
  /** Chỉ dùng ở bước "phone" — quay lại trang chủ. */
  onBack: () => void;
}

// Tài khoản demo để mọi người thử nhanh — tất cả dùng chung PIN dưới đây.
// Bác sĩ có 2 số cố định; bệnh nhân chính là 51/52, còn 06–25 là số phụ chọn
// ngẫu nhiên để phân tán tải qua nhiều account.
const DEMO_PIN = "123456";
const DEMO_DOCTORS = ["0830000001", "0830000005"];
const DEMO_PATIENTS_MAIN = ["0830000051", "0830000052"];

function randomSecondaryPatient(): string {
  const xx = Math.floor(Math.random() * (25 - 6 + 1)) + 6; // 6..25
  return `08300000${String(xx).padStart(2, "0")}`;
}

function formatCountdown(totalSeconds: number): string {
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return `${minutes}:${String(seconds).padStart(2, "0")}`;
}

/**
 * Luồng đăng nhập 2 bước (số điện thoại -> mã PIN) + đổi PIN lần đầu.
 *
 * Backend không có endpoint tra số điện thoại riêng — POST /auth/login xác
 * thực phone+PIN cùng lúc trong một lời gọi (src/modules/auth/service.py),
 * và trả về đúng một thông báo lỗi chung cho cả hai trường hợp sai số/sai
 * PIN. Nên việc tách 2 bước ở đây thuần là UI phía client: dữ liệu chỉ thật
 * sự gửi lên backend ở bước nhập PIN.
 */
export default function LoginScreen({ onBack }: Props) {
  const [step, setStep] = useState<Step>("phone");
  const [phone, setPhone] = useState("");
  const [pin, setPin] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // 429 (khoá đăng nhập / giới hạn IP): khoá form đến khi hết retry_after_seconds.
  const [lockRemaining, setLockRemaining] = useState(0);
  const locked = lockRemaining > 0;

  useEffect(() => {
    if (lockRemaining <= 0) return;
    const timer = window.setTimeout(() => setLockRemaining((value) => Math.max(0, value - 1)), 1_000);
    return () => window.clearTimeout(timer);
  }, [lockRemaining]);

  const lockNote = locked ? (
    <p className="rail-note" role="status">Có thể thử lại sau {formatCountdown(lockRemaining)}</p>
  ) : null;

  // Backend đánh dấu must_change_password: phải đổi PIN trước khi dùng portal.
  const [pendingTokens, setPendingTokens] = useState<AuthTokenResponse | null>(null);
  const [newPin, setNewPin] = useState("");
  const [confirmPin, setConfirmPin] = useState("");

  async function submitPhone(event: React.FormEvent) {
    event.preventDefault();
    const result = cleanPhoneNumber(phone);
    if (!result.ok) {
      setError(result.error);
      return;
    }

    setBusy(true);
    setError(null);
    await delay(MIN_STEP_DELAY_MS);
    setPhone(result.cleaned!);
    setStep("pin");
    setBusy(false);
  }

  function backToPhone() {
    setPin("");
    setError(null);
    setStep("phone");
  }

  // Lõi đăng nhập dùng chung cho form nhập PIN và các nút tài khoản demo.
  async function authenticate(phoneNumber: string, pinCode: string) {
    setBusy(true);
    setError(null);

    try {
      const [tokens] = await Promise.all([api.login(phoneNumber, pinCode), delay(MIN_STEP_DELAY_MS)]);

      if (tokens.user.role !== "DOCTOR" && tokens.user.role !== "ADMIN" && tokens.user.role !== "PATIENT") {
        setError("Tài khoản này chưa có quyền truy cập web RemindRx.");
        return;
      }

      if (tokens.must_change_password) {
        // Giữ token trong màn hình; commit session sau khi PIN mới thành công
        // để App không unmount LoginScreen giữa chừng. submitChangePin đọc `pin`
        // làm PIN cũ nên phải đồng bộ cả phone/pin ở đây (quan trọng với nút demo).
        setPhone(phoneNumber);
        setPin(pinCode);
        setPendingTokens(tokens);
        setStep("changePin");
        return;
      }

      setSession(sessionFromTokens(tokens));
    } catch (err) {
      const limited = loginRateLimit(err);
      if (limited) {
        setPin("");
        setError(limited.message);
        setLockRemaining(limited.seconds);
      } else if (err instanceof ApiError) {
        setPin("");
        setError(err.message);
      } else if (err instanceof TypeError) {
        setError("Không thể kết nối máy chủ, vui lòng kiểm tra kết nối và thử lại.");
      } else {
        setPin("");
        setError("Không đăng nhập được, vui lòng thử lại.");
      }
    } finally {
      setBusy(false);
    }
  }

  async function submitPin(event: React.FormEvent) {
    event.preventDefault();
    if (locked) return;
    await authenticate(phone, pin);
  }

  // Nút demo: điền sẵn số + PIN rồi đăng nhập luôn một chạm.
  async function loginWithDemo(phoneNumber: string) {
    if (busy || locked) return;
    setPhone(phoneNumber);
    setPin(DEMO_PIN);
    await authenticate(phoneNumber, DEMO_PIN);
  }

  async function submitChangePin(event: React.FormEvent) {
    event.preventDefault();
    const tokens = pendingTokens;
    if (!tokens) return;
    if (newPin !== confirmPin) {
      setError("Mã PIN nhập lại không khớp");
      return;
    }

    setBusy(true);
    setError(null);

    try {
      await api.changePassword(pin, newPin, tokens.access_token);
      setSession(sessionFromTokens(tokens));
      setPendingTokens(null);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Không đổi được mã PIN");
    } finally {
      setBusy(false);
    }
  }

  if (step === "changePin" && pendingTokens) {
    return (
      <div className="login-wrap">
        <form className="card login-card" onSubmit={submitChangePin}>
          <div className="card-head">
            <h2>Đổi mã PIN lần đầu</h2>
          </div>
          <div className="card-body">
            <p className="rail-note">
              Tài khoản <b>{pendingTokens.user.phone}</b> đang dùng mã PIN tạm. Đặt mã mới (6 chữ số) để tiếp tục.
            </p>

            <label>
              Mã PIN mới
              <input
                type="password"
                inputMode="numeric"
                pattern="\d{6}"
                maxLength={6}
                required
                value={newPin}
                onChange={(event) => setNewPin(event.target.value)}
              />
            </label>

            <label>
              Nhập lại mã PIN mới
              <input
                type="password"
                inputMode="numeric"
                pattern="\d{6}"
                maxLength={6}
                required
                value={confirmPin}
                onChange={(event) => setConfirmPin(event.target.value)}
              />
            </label>

            {error && (
              <div className="errors">
                <b>{error}</b>
              </div>
            )}

            <div className="row-actions">
              <button className="btn primary" type="submit" disabled={busy}>
                {busy ? "Đang lưu…" : "Lưu mã PIN & vào portal"}
              </button>
              <button
                className="btn ghost"
                type="button"
                onClick={() => {
                  setSession(null);
                  setPendingTokens(null);
                  setError(null);
                  setStep("phone");
                  setPhone("");
                  setPin("");
                }}
              >
                Huỷ
              </button>
            </div>
          </div>
        </form>
      </div>
    );
  }

  if (step === "pin") {
    return (
      <div className="login-wrap">
        <form className="card login-card" onSubmit={submitPin}>
          <div className="card-head">
            <h2>Nhập mã PIN</h2>
          </div>
          <div className="card-body">
            <div className="login-phone-display">
              <span>{phone}</span>
              <button className="link-btn" type="button" onClick={backToPhone}>
                Đổi số khác
              </button>
            </div>

            <label htmlFor="pin-input">Mã PIN</label>
            <PinDotInput id="pin-input" value={pin} onChange={setPin} autoFocus disabled={busy} />

            <span className="link-btn" aria-disabled="true">Quên mật khẩu?</span>

            {error && (
              <div className="errors">
                <b>{error}</b>
              </div>
            )}
            {lockNote}

            <div className="row-actions">
              <button className="btn primary" type="submit" disabled={pin.length < 6 || busy || locked}>
                {busy ? "Đang đăng nhập…" : "Đăng nhập"}
              </button>
            </div>
          </div>
        </form>
      </div>
    );
  }

  return (
    <div className="login-wrap">
      <form className="card login-card" onSubmit={submitPhone}>
        <div className="card-head">
          <h2>RemindRx</h2>
        </div>
        <div className="card-body">
          <p className="rail-note">Nhập số điện thoại đã đăng ký để tiếp tục.</p>

          <label>
            Số điện thoại
            <input
              type="tel"
              autoComplete="username"
              placeholder="0901234567"
              autoFocus
              required
              value={phone}
              onChange={(event) => setPhone(event.target.value)}
            />
          </label>

          {error && (
            <div className="errors">
              <b>{error}</b>
            </div>
          )}
          {lockNote}

          <div className="row-actions">
            <button className="btn primary" type="submit" disabled={busy || locked}>
              Tiếp tục
            </button>
          </div>

          <button className="link-btn login-back" type="button" onClick={onBack}>
            ← Trang chủ
          </button>

          <div className="login-demo">
            <span className="login-demo-title">Tài khoản demo · PIN {DEMO_PIN}</span>
            <p className="login-demo-hint">Bấm một tài khoản để đăng nhập nhanh.</p>

            <div className="login-demo-group">
              <span className="login-demo-label">Bác sĩ</span>
              <div className="login-demo-row">
                {DEMO_DOCTORS.map((phoneNumber) => (
                  <button
                    key={phoneNumber}
                    type="button"
                    className="btn sm"
                    disabled={busy || locked}
                    onClick={() => loginWithDemo(phoneNumber)}
                  >
                    {phoneNumber}
                  </button>
                ))}
              </div>
            </div>

            <div className="login-demo-group">
              <span className="login-demo-label">Bệnh nhân</span>
              <div className="login-demo-row">
                {DEMO_PATIENTS_MAIN.map((phoneNumber) => (
                  <button
                    key={phoneNumber}
                    type="button"
                    className="btn sm"
                    disabled={busy || locked}
                    onClick={() => loginWithDemo(phoneNumber)}
                  >
                    {phoneNumber}
                  </button>
                ))}
                <button
                  type="button"
                  className="btn sm ghost"
                  disabled={busy || locked}
                  onClick={() => loginWithDemo(randomSecondaryPatient())}
                >
                  Ngẫu nhiên 06–25
                </button>
              </div>
            </div>
          </div>
        </div>
      </form>
    </div>
  );
}
