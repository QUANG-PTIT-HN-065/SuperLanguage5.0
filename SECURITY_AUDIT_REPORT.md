# Báo Cáo Kiểm Tra & Khắc Phục Lỗ Hổng Bảo Mật — SuperLanguage 5.0

**Ngày kiểm tra:** 2026-12-28  
**Phạm vi:** `Backend/` (FastAPI + Supabase), `Frontend/` (TypeScript + Vite)

---

## Tóm tắt tổng quan

| Mức độ | Số lượng | Trạng thái |
|---|---:|---|
| Critical | 1 | Đã vá |
| High | 3 | Đã vá |
| Medium | 2 | Đã vá |
| Low / Hardening | 3 | Đã vá |

---

## Chi tiết các lỗ hổng & Cách khắc phục

### 1. [CRITICAL] Stored XSS trên Admin Dashboard (Nguy cơ chiếm quyền Admin)
- **Vị trí:**
  - `Frontend/src/types/admin/dashboard.ts` (`renderTopicsTable`, `renderUsersTable`)
  - `Frontend/src/types/admin/vocabulary.ts` (modal chi tiết từ vựng)
  - `Backend/app/schemas/profile.py` (`ProfileUpdate.display_name`)
- **Mô tả lỗ hổng:**  
  Người dùng thường có thể đặt `display_name` chứa thẻ HTML/JS (ví dụ `<svg onload=...>`) qua `PATCH /api/v1/me`. Khi Admin mở Dashboard, `dashboard.ts` chèn trực tiếp `user.display_name`, `user.username`, `user.email`, `topic.name`, `topic.description` vào `innerHTML` mà không escape. Vì cookie phiên không có `HttpOnly`, mã JS độc hại có thể đọc token hoặc gọi các API quản trị bằng quyền Admin. Tương tự, `vocabulary.ts` chèn dữ liệu từ vựng trực tiếp vào `innerHTML` trong modal chi tiết.
- **Cách khắc phục đã áp dụng:**
  - Thêm hàm `escapeHtml(...)` và bọc toàn bộ trường dữ liệu động trước khi đưa vào `innerHTML` trong `Frontend/src/types/admin/dashboard.ts`.
  - Thay `innerHTML` bằng `document.createElement` + `textContent` trong `Frontend/src/types/admin/vocabulary.ts`.
  - Bổ sung `pattern=r"^[^<>]+$"` cho `display_name` trong `Backend/app/schemas/profile.py` để chặn ký tự HTML ngay từ tầng API.

---

### 2. [HIGH] Gian lận XP, Mastery & Tiến trình Mini-game (Client-Trusted Logic)
- **Vị trí:**
  - `Backend/app/api/endpoints/minigame.py` (`GET /state`, `POST /progress`)
  - `Frontend/src/pages/minigame/minigame.ts` (`loadDatabaseGameState`, `saveGameProgress`)
- **Mô tả lỗ hổng:**  
  `POST /api/v1/minigame/progress` trước đây tin hoàn toàn giá trị `xp` (tối đa `5000`/request) và danh sách `word_ids` do client gửi lên, không kiểm tra phiên chơi. Người dùng đã đăng nhập có thể gửi request lặp lại để farm XP vô hạn, nâng `mastery_level` lên tối đa, leo bảng xếp hạng và đổi XP lấy Coin tại `POST /api/v1/shop/exchange`.
- **Cách khắc phục đã áp dụng:**
  - Khi gọi `GET /api/v1/minigame/state`, backend cấp thêm `run_token` (JWT HS256 ký bằng `SUPABASE_SECRET_KEY`, chứa `sub`, `jti`, danh sách `word_ids` hợp lệ của lượt chơi và thời hạn 2 giờ).
  - `POST /api/v1/minigame/progress` bắt buộc gửi `run_token`, xác thực chữ ký và chủ sở hữu (`sub == user_id`), lọc `word_ids` chỉ nằm trong danh sách thẻ được cấp của lượt chơi đó, giới hạn tối đa `350` XP/lần lưu và tối đa `1500` XP tích lũy cho mỗi `run_token`.
  - Cập nhật `Frontend/src/pages/minigame/minigame.ts` lưu `game.runToken` từ `/state` và gửi kèm trong `saveGameProgress()`.
- **Khuyến nghị thêm:** Cần áp dụng cơ chế xác thực tương tự cho `POST /api/v1/lessons/topics/{topic_id}/dungeon-progress` nếu muốn ngăn người chơi đánh dấu hoàn thành ải trực tiếp qua API.

---

### 3. [HIGH] Thiếu Rate Limit ở Login thường & Các endpoint OTP / Khôi phục mật khẩu
- **Vị trí:**
  - `Backend/app/api/endpoints/auth.py` (`/login`, `/send-otp`, `/recover`, `/resend-signup-otp`, `/verify-otp`, `/reset-password-otp`)
  - `Backend/app/core/login_rate_limit.py`
- **Mô tả lỗ hổng:**  
  Trước đây chỉ `POST /api/v1/auth/admin/login` gọi `check_login_rate_limit(...)`. Endpoint `/login` của học viên và các endpoint OTP (`/recover`, `/send-otp`, ...) không có giới hạn tần suất, tạo nguy cơ brute-force mật khẩu hoặc lợi dụng `/recover` để spam email / đốt hạn mức Resend. Ngoài ra `request.client.host` phía sau proxy (Cloudflare/Render) dễ gom nhầm IP proxy cho nhiều người dùng.
- **Cách khắc phục đã áp dụng:**
  - Gắn `check_login_rate_limit(request, str(data.email))` cho `POST /api/v1/auth/login`.
  - Bổ sung `check_otp_rate_limit(...)` (giới hạn 5 lần / 300 giây theo từng cặp action+email và action+IP) và áp dụng cho `/send-otp`, `/recover`, `/resend-signup-otp`, `/verify-otp`, `/reset-password-otp`.
  - Cập nhật `_client_ip(request)` ưu tiên `CF-Connecting-IP` và `X-Forwarded-For` trước khi fallback về `request.client.host`.

---

### 4. [HIGH] Thiếu kiểm soát AI Quota ở `writing` và `minigame/evaluate`
- **Vị trí:**
  - `Backend/app/api/endpoints/writing.py` (`GET /topics`, `POST /evaluate`)
  - `Backend/app/api/endpoints/minigame.py` (`POST /evaluate`)
- **Mô tả lỗ hổng:**  
  Các endpoint gọi LLM ở `writing` và `minigame/evaluate` không gọi `consume_daily_ai_call(profile)`, cho phép người dùng đã đăng nhập gọi AI liên tục không giới hạn và làm cạn kiệt API key của hệ thống.
- **Cách khắc phục đã áp dụng:**
  - Gọi `consume_daily_ai_call(profile)` trước khi thực thi AI trong `GET /api/v1/writing/topics`, `POST /api/v1/writing/evaluate`, và `POST /api/v1/minigame/evaluate`.

---

### 5. [MEDIUM] Cookie xác thực thiếu cờ `Secure` trên HTTPS
- **Vị trí:** `Frontend/src/types/shared/api-client.ts` (`writeAuthCookie`)
- **Mô tả lỗ hổng:**  
  `document.cookie` được ghi với `SameSite=Lax` nhưng không gắn `; Secure` khi chạy trên HTTPS.
- **Cách khắc phục đã áp dụng:**
  - Tự động gắn `; Secure` khi `window.location.protocol === "https:"`.
- **Khuyến nghị dài hạn:** Chuyển sang mô hình Backend cấp cookie `HttpOnly; Secure; SameSite=Lax` cho `access_token` và `refresh_token` để JS không thể đọc trực tiếp token.

---

### 6. [MEDIUM] Endpoint Debug `/test-supabase` công khai & Lộ chi tiết lỗi nội bộ
- **Vị trí:**
  - `Backend/app/main.py` (`GET /test-supabase`)
  - `Backend/app/api/endpoints/admin.py` (`upload_rag_document`)
- **Mô tả lỗ hổng:**  
  `/test-supabase` cho phép truy cập không cần đăng nhập, trả về `supabase_url` và in thẳng `str(e)` khi lỗi. Tương tự, `admin.py` trả thẳng `{exc}` ra HTTP response khi lỗi Vector DB.
- **Cách khắc phục đã áp dụng:**
  - Yêu cầu `Depends(get_current_admin_profile)` trên `/test-supabase`, bỏ `supabase_url` khỏi response, và trả thông báo lỗi chung (chỉ ghi chi tiết exception vào server log).
  - Loại bỏ `{exc}` khỏi thông báo lỗi HTTP trong `upload_rag_document`.

---

### 7. [LOW / HARDENING] Các điểm gia cố bổ sung
- **HTML Injection trong email cảnh báo:** Bọc `html.escape(display_name or email)` trong `_send_inactivity_warning` (`Backend/app/services/admin.py`).
- **Ràng buộc `avatar_url`:** Siết regex từ `^https://` thành `^https://[^\s"'<>]+$` trong `Backend/app/schemas/profile.py`.
- **Dọn cấu hình trùng lặp:** Xóa dòng khai báo lặp `RESEND_API_KEY` trong `Backend/app/core/config.py`.
