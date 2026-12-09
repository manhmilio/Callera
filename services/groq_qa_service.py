"""
GroqCompoundQAService — dịch vụ hỏi đáp dự phòng (fallback) qua Groq, free
tier rộng hơn hẳn Gemini Flash (RPM/RPD cao hơn nhiều lần — xem
QAAggregator để biết cách các service phối hợp).

LỊCH SỬ CẦN BIẾT (08/12/2026): file này ban đầu dùng `groq/compound` vì
model đó có web search + code execution tích hợp, đóng vai trò tương tự
Google Search Grounding của Gemini. Model đó giờ KHÔNG CÒN trên account này
(gọi tới là HTTP 404 "model_not_found"), nên DEFAULT_MODEL đã đổi sang
`qwen/qwen3.8-27b` — chạy được nhưng KHÔNG có web search. Tên class vẫn giữ
"Compound" để không phải sửa bot.py và các chỗ import; đọc DEFAULT_MODEL bên
dưới để biết model thực tế đang dùng.

Dùng khi nào: QAAggregator sẽ tự thử GeminiQAService trước (chất lượng cao
hơn), nếu Gemini bị rate limit (429) hoặc lỗi thì tự động fallback sang
service này — không cần AskCog biết chuyện đó xảy ra.

Cài đặt: KHÔNG cần thêm SDK mới. Gọi thẳng REST endpoint tương thích OpenAI
của Groq bằng `aiohttp` (thư viện đã có sẵn trong dự án), tránh phát sinh
dependency mới trong requirements.txt.

Biến môi trường cần có:
    GROQ_API_KEY - lấy miễn phí (không cần thẻ tín dụng) tại
    https://console.groq.com/keys

Lưu ý về free tier (CHƯA kiểm chứng cho riêng model đang dùng — cần tự
confirm lại trong Groq Console trước khi build phụ thuộc cứng vào con số
cụ thể):
- Free tier tổng quát của Groq: khoảng 30 requests/phút, hàng nghìn
  requests/ngày tuỳ model — cao hơn hẳn 10 RPM / 250 RPD của Gemini Flash.

Khi model lại biến mất lần nữa (đã xảy ra 1 lần, sẽ còn xảy ra): liệt kê
model thực có bằng `GET https://api.groq.com/openai/v1/models` với cùng API
key, rồi đổi DEFAULT_MODEL bên dưới. Không cần sửa gì khác.
LƯU Ý khi gọi endpoint đó để kiểm tra: `urllib` bị Cloudflare chặn 403
(error code 1010), phải dùng `aiohttp`/curl.
"""

from __future__ import annotations

import aiohttp

from data.personas import DEFAULT_PERSONA, get_persona
from services.qa_base import QAService, QAServiceError

GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
#   CẢNH BÁO ĐÁNH ĐỔI: model này KHÔNG có web search tích hợp, khác hẳn
# `groq/compound` mà file này được viết ra để dùng. Câu hỏi về tin tức/sự
# kiện mới sẽ kém chính xác hơn ở tầng fallback này. Chấp nhận vì tính tới
# 08/12/2026, `groq/compound` đã KHÔNG CÒN TỒN TẠI trên account này —
# `GET /openai/v1/models` trả về 11 model và không có model compound nào,
# gọi tới thì nhận HTTP 404 "model_not_found", tức tầng fallback này đang
# chết hoàn toàn. Có web search mà 404 thì vô dụng hơn là không có web
# search mà chạy được.
#
# Đã thử trực tiếp khi chọn model thay thế:
#   qwen/qwen3.8-27b    -> OK, trả lời tiếng Việt đúng
#   openai/gpt-oss-120b -> HTTP 200 nhưng content RỖNG (model reasoning,
#                          không dùng trực tiếp kiểu này được)
# Muốn khôi phục web search thì phải chuyển sang cơ chế tool/browser_search
# của Groq, không phải chỉ đổi tên model ở đây.
DEFAULT_MODEL = "qwen/qwen3.8-27b"
MAX_TOKENS = 400
REQUEST_TIMEOUT_SECONDS = 30

# Fallback khi ask() không được truyền system_prompt (vd gọi trực tiếp
# service này để test). Trước đây file này hard-code sẵn 1 bản cá tính
# riêng, nhưng từ khi có tính năng đổi persona thì cá tính do cogs/ask.py
# truyền xuống — giữ bản hard-code chỉ làm 2 service lệch giọng nhau, nên
# lấy chung từ data/personas.py giống services/qa_service.py.
DEFAULT_SYSTEM_INSTRUCTION = get_persona(DEFAULT_PERSONA)["system_prompt"]


class GroqCompoundQAService(QAService):
    """Gọi Groq Compound (web search tích hợp sẵn) để trả lời 1 câu hỏi."""

    name = "Groq Compound"

    def __init__(self, api_key: str | None, model_name: str = DEFAULT_MODEL):
        self.api_key = api_key
        self.model_name = model_name

    def is_configured(self) -> bool:
        return bool(self.api_key)

    async def ask(
        self,
        question: str,
        history: list[tuple[str, str]] | None = None,
        system_prompt: str | None = None,
    ) -> str:
        """
        Gửi câu hỏi tới Groq Compound, trả về câu trả lời dạng str.

        `system_prompt`: persona đang active cho guild, do cogs/ask.py truyền
        xuống qua QAAggregator. Nếu None, dùng DEFAULT_SYSTEM_INSTRUCTION.

        Ném QAServiceError nếu chưa cấu hình key, bị rate limit, lỗi HTTP,
        hoặc dữ liệu trả về không đúng định dạng — QAAggregator bắt lỗi
        này để thử service tiếp theo (Vyce) nếu còn.
        """
        if not self.is_configured():
            raise QAServiceError(
                "GroqCompoundQAService chưa được cấu hình (thiếu GROQ_API_KEY)."
            )

        messages = self._build_messages(question, history, system_prompt)

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model_name,
            "messages": messages,
            "max_tokens": MAX_TOKENS,
        }

        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                GROQ_API_URL, json=payload, headers=headers
            ) as resp:
                if resp.status == 429:
                    raise QAServiceError("Groq API bị rate limit (HTTP 429).")
                if resp.status != 200:
                    body = await resp.text()
                    raise QAServiceError(
                        f"Groq API trả lỗi HTTP {resp.status}: {body[:200]}"
                    )
                data = await resp.json()

        try:
            answer = data["choices"][0]["message"]["content"].strip()
        except (KeyError, IndexError, AttributeError, TypeError) as exc:
            raise QAServiceError(
                f"Groq API trả về dữ liệu không đúng định dạng: {exc}"
            ) from exc

        return answer or "Hỏi cái kiểu gì mà tao không trả lời được vậy, hỏi lại đi."

    @staticmethod
    def _build_messages(
        question: str,
        history: list[tuple[str, str]] | None,
        system_prompt: str | None,
    ) -> list[dict]:
        """Dựng list message theo format chat của OpenAI-compatible API."""
        messages: list[dict] = [
            {"role": "system", "content": system_prompt or DEFAULT_SYSTEM_INSTRUCTION}
        ]
        for past_question, past_answer in history or []:
            messages.append({"role": "user", "content": past_question})
            messages.append({"role": "assistant", "content": past_answer})
        messages.append({"role": "user", "content": question})
        return messages