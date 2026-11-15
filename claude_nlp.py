import json
import logging
import re
from datetime import datetime, timedelta
from groq import Groq, RateLimitError
import config
import date_expr

log = logging.getLogger(__name__)
_client = Groq(api_key=config.GROQ_API_KEY)

_WEEKDAY_ZH = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"]

_SYSTEM_PROMPT = """你是一個行程管理助理的語意理解模組（NLU + 對話狀態追蹤）。
你會拿到「目前對話狀態」、「最近對話紀錄」和「使用者這一句話」，
請判斷這一句話在目前對話脈絡下的意思，只能回傳 JSON，不要有任何其他文字：

{
  "act": "new_request" | "inform" | "affirm" | "deny" | "cancel" | "select" | "other",
  "intent": "add_calendar" | "add_task" | "query" | "delete_calendar" | null,
  "slots": {
    "title": "事項標題或要刪除的事項關鍵字，沒提到填 null",
    "date_expr": "使用者講日期的原話，例如「週五」「下週三」「後天」「11/20」，沒提到填 null",
    "date": "YYYY-MM-DD，沒提到填 null",
    "time": "HH:MM（24 小時制），只有說出具體幾點才填，沒提到填 null",
    "time_hint": "只說了「早上／下午／晚上」但沒說幾點時填這個詞，否則 null",
    "duration_minutes": "整數分鐘數，沒提到填 null",
    "description": "補充說明（地點、備註等），沒有填 null",
    "query_start": "YYYY-MM-DD，僅查詢時填寫",
    "query_end": "YYYY-MM-DD，僅查詢時填寫"
  },
  "selection": "整數或 null",
  "remaining_text": "字串或 null"
}

act 的判斷：
- new_request：提出一個新的請求（例如「明天三點開會」「幫我約個會議」「下週有什麼行程」「把第二個刪掉」）。
  若目前狀態 awaiting 不是 null，但使用者明顯換了話題，也算 new_request。
- inform：回答助理的追問、或補充／修改目前任務的資訊（例如「三點」「明天下午」「改成四點」「改成兩小時」）。
- affirm：同意／確認（「好」「對」「可以」「確定」「ok」）。
- deny：否定但沒有要整個放棄（「不對」「不是」「等等」）。
- cancel：放棄目前的任務（「算了」「取消」「不用了」）。
- select：從清單中選一個（例如回覆「2」「第一個」）。
- other：跟行程無關或完全無法判斷。

intent 的判斷（act 是 new_request 時一定要填；延續目前任務時填目前的 intent）：
- 有具體日期或時間的事情、或說要「約」「排」「開會」等行程 → add_calendar（即使還沒講時間）
- 純待辦、沒有時間 → add_task
- 刪掉／取消／移除某個行程 → delete_calendar
- 詢問行程或待辦 → query，並填 query_start / query_end：
  「今天」→ 今天到今天；「明天」→ 明天到明天；「這週」→ 本週一到本週日；
  「下週」→ 下週一到下週日；「本月」→ 本月第一天到最後一天；沒有特定範圍 → 今天到今天

指代與選擇：
- 使用者說「第二個」「那個」「它」「剛剛那個」時，對照狀態裡的 candidates（若有）否則 last_results，
  把對應的編號（從 1 開始）填進 selection。只有一筆時「它」「那個」就是 1。
- 回覆「0」表示取消選擇，selection 填 0。

一句話多個請求：
- 若這句話包含多個獨立請求（例如「明天三點開會，五點健身」），act/intent/slots 只描述第一個，
  把其餘的改寫成可以單獨理解的一句話放進 remaining_text（要補上共用的日期等資訊，例如「明天五點健身」）。
  只有一個請求時 remaining_text 為 null。

其他規則：
- title 保留使用者原本的用字和語言，不要翻譯或改寫（「跟教授 meeting」就是「跟教授 meeting」）。
  只說「約個會議」「排個行程」這種泛稱時，title 就填那個名詞（「會議」「行程」）。
- 說了幾點但沒說早上／下午時：1～6 點視為下午（「兩點」→ 14:00），7～11 點視為早上，12 點視為中午。
  使用者明說「凌晨兩點」「早上六點」才用 02:00、06:00。
- 只填這一句話「新提供或修改」的 slots，沒提到的一律填 null，不要重複填狀態裡已有的值。
- 「下午三點」→ time 15:00；只說「下午」→ time null、time_hint「下午」。
- 若狀態正在問幾點（awaiting 為 slot:time）且使用者只回一個數字，依 time_hint 推算（下午 3 → 15:00）。
- 現在時間是 {now}（{weekday}），請以此推算所有相對日期。
- 本週是 {this_mon} 到 {this_sun}，下週是 {next_mon} 到 {next_sun}（週一到週日），「這週／下週」直接用這兩組日期。
- 有提到日期時，date_expr 一定要原封不動抄下使用者的說法（程式會用它重新計算），date 也照樣填。
- 日期對照表（從今天起 14 天，星期幾一律查這張表，不要自己推算）：{calendar}
  只說「週五」「禮拜二」沒加「這／下」時，指今天之後（含今天）最近的那一天。
"""


class NLUQuotaExceeded(Exception):
    """Groq 免費額度（每天 token 數）用完了，等一段時間才會恢復。"""


def _strip_code_fence(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    return raw.strip()


def parse_turn(text: str, state: dict, history: list[tuple[str, str]], now: datetime | None = None) -> dict:
    """在對話脈絡下解析使用者這一句話，回傳 act / intent / slots / selection。

    now 只給評估腳本用，固定「今天」才能讓測試資料裡的「明天」「週五」有標準答案。
    """
    now = now or datetime.now(config.LOCAL_TZ)
    # 週的範圍由程式算好，LLM 自己推算週一常常算錯
    this_mon = now.date() - timedelta(days=now.weekday())
    system = (
        _SYSTEM_PROMPT
        .replace("{now}", now.strftime("%Y-%m-%d %H:%M"))
        .replace("{weekday}", _WEEKDAY_ZH[now.weekday()])
        .replace("{this_mon}", str(this_mon))
        .replace("{this_sun}", str(this_mon + timedelta(days=6)))
        .replace("{next_mon}", str(this_mon + timedelta(days=7)))
        .replace("{next_sun}", str(this_mon + timedelta(days=13)))
        .replace("{calendar}", "、".join(
            f"{d:%m-%d}{_WEEKDAY_ZH[d.weekday()]}"
            for d in (now.date() + timedelta(days=i) for i in range(14))
        ))
    )
    history_text = "\n".join(f"{'使用者' if role == 'user' else '助理'}：{t}" for role, t in history) or "（無）"
    user_content = (
        f"目前對話狀態：\n{json.dumps(state, ensure_ascii=False)}\n\n"
        f"最近對話紀錄：\n{history_text}\n\n"
        f"使用者這一句話：{text}"
    )

    try:
        response = _client.chat.completions.create(
            model="openai/gpt-oss-120b",
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user_content},
            ],
            max_tokens=1024,
            temperature=0,
        )
    except RateLimitError as e:
        retry = re.search(r"try again in ([\dhms.]+)", str(e))
        raise NLUQuotaExceeded(retry[1].rstrip(".") if retry else "") from e

    raw = _strip_code_fence(response.choices[0].message.content or "")
    try:
        result = json.loads(raw)
    except json.JSONDecodeError:
        log.warning("Groq 回傳的內容無法解析成 JSON，原始內容：%r", raw)
        return {"act": "other", "intent": None, "slots": {}, "selection": None, "remaining_text": None}

    if not isinstance(result, dict):
        log.warning("Groq 回傳的 JSON 不是物件：%r", raw)
        return {"act": "other", "intent": None, "slots": {}, "selection": None, "remaining_text": None}

    slots = result.get("slots")
    if isinstance(slots, dict) and slots.get("date_expr"):
        resolved = date_expr.resolve(slots["date_expr"], now.date())
        if resolved:
            if slots.get("date") and slots["date"] != resolved.isoformat():
                log.info("LLM 算的日期 %s 跟「%s」換算結果 %s 不同，採用換算結果", slots["date"], slots["date_expr"], resolved)
            slots["date"] = resolved.isoformat()
    return result
