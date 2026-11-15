"""對話狀態追蹤（DST）與對話策略（Policy）。

這裡只放純邏輯，不呼叫 Discord / Google / Groq，方便單獨測試：
- DialogueState：每個頻道一份，記住目前在進行的任務、已填的 slots、等待使用者回覆什麼
- step()：吃 NLU 結果、更新 state、決定下一步 Action，實際執行交給 bot.py
"""
import re
import time
from collections import deque
from datetime import date, datetime
from dataclasses import dataclass, field

STATE_TTL_SECONDS = 300
HISTORY_TURNS = 8

REQUIRED_SLOTS = {
    "add_calendar": ["title", "date", "time"],
    "add_task": ["title"],
    "delete_calendar": ["title"],
    "query": [],
}

SLOT_QUESTIONS = {
    "title": "要記什麼事情？",
    "date": "哪一天？",
    "time": "幾點？",
}

FALLBACK_REPLY = "我不太確定你的意思，可以再說清楚嗎？\n例如：「明天下午三點開會」或「待辦：準備報告」"

NLU_SLOT_KEYS = ("title", "date", "time", "time_hint", "duration_minutes", "description", "query_start", "query_end")
MAX_DURATION_MINUTES = 24 * 60
VALID_ACTS = {"new_request", "inform", "affirm", "deny", "cancel", "select", "other"}
# 「幫我記個待辦」「排個行程」裡的泛稱不是真的標題，當作沒填，讓 policy 追問內容
GENERIC_TITLES = {
    "add_task": {"待辦", "待辦事項", "事項", "事情", "一件事", "todo", "to-do", "task"},
    "add_calendar": {"行程", "事情", "活動", "一個行程", "event"},
}
# 同一個 slot 問到第幾次還答不出來就放棄，避免無限追問
MAX_ASKS_PER_SLOT = 3


@dataclass
class Action:
    # ask / confirm / execute / search_delete / reply
    kind: str
    text: str = ""


@dataclass
class DialogueState:
    intent: str | None = None
    slots: dict = field(default_factory=dict)
    # None / "slot:<name>" / "confirm" / "select"
    awaiting: str | None = None
    # 刪除時搜尋到的候選事件
    candidates: list = field(default_factory=list)
    # 這個任務花了幾輪，多輪拼湊出來的行程在寫入前會先確認
    turns: int = 0
    # 每個 slot 被問過幾次
    asks: dict = field(default_factory=dict)
    # 上一個完成的動作產生的事件（查詢結果、剛新增的事件），讓「第二個」「它」這類指代有對象
    last_results: list = field(default_factory=list)
    history: deque = field(default_factory=lambda: deque(maxlen=HISTORY_TURNS))
    # 一句話裡的其他請求（「三點開會，五點健身」的後半），目前任務結束後依序處理
    queue: list = field(default_factory=list)
    expires_at: float = 0.0

    def reset_task(self):
        self.intent = None
        self.slots = {}
        self.awaiting = None
        self.candidates = []
        self.turns = 0
        self.asks = {}

    def missing_slots(self) -> list[str]:
        return [s for s in REQUIRED_SLOTS.get(self.intent, []) if not self.slots.get(s)]

    def add_turn(self, role: str, text: str):
        self.history.append((role, text))

    def for_nlu(self) -> dict:
        """給 NLU 看的狀態摘要，只放 LLM 需要的欄位。"""
        return {
            "intent": self.intent,
            "slots": {k: v for k, v in self.slots.items() if k != "target"},
            "awaiting": self.awaiting,
            "candidates": [f"{i}. {c['title']}｜{c['start']}" for i, c in enumerate(self.candidates, 1)],
            "last_results": [f"{i}. {r['title']}｜{r['start']}" for i, r in enumerate(self.last_results, 1)],
        }


class DialogueManager:
    def __init__(self, ttl: float = STATE_TTL_SECONDS):
        self._ttl = ttl
        self._states: dict[int, DialogueState] = {}

    def get(self, channel_id: int) -> DialogueState:
        state = self._states.get(channel_id)
        if state is None or time.time() > state.expires_at:
            # 閒置太久就整份重來，避免五分鐘後一句「好」被當成確認舊的操作
            state = DialogueState()
            self._states[channel_id] = state
        state.expires_at = time.time() + self._ttl
        return state


def _ask_next_slot(state: DialogueState) -> Action:
    slot = state.missing_slots()[0]
    state.asks[slot] = state.asks.get(slot, 0) + 1
    if state.asks[slot] >= MAX_ASKS_PER_SLOT:
        state.reset_task()
        return Action("reply", "抱歉，我一直沒抓到你的意思，先取消這次操作，可以換個說法整句重新講一次嗎？")
    state.awaiting = f"slot:{slot}"
    question = SLOT_QUESTIONS[slot]
    if slot == "time" and state.slots.get("time_hint"):
        question = f"{state.slots['time_hint']}幾點？"
    if slot == "title" and state.intent == "delete_calendar":
        question = "要刪掉哪個行程？"
    return Action("ask", question)


def _short_time(iso_str: str) -> str:
    try:
        if len(iso_str) == 10:
            return datetime.fromisoformat(iso_str).strftime("%m/%d（整天）")
        return datetime.fromisoformat(iso_str).strftime("%m/%d %H:%M")
    except ValueError:
        return iso_str


def _normalize_date(value) -> str | None:
    """LLM 偶爾會給 10/26、2026/10/26 這種格式，統一成 YYYY-MM-DD；看不懂就當沒填，讓 policy 再問一次。"""
    text = str(value).strip().replace("/", "-")
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        pass
    m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", text)
    if m:
        try:
            return date(date.today().year, int(m[1]), int(m[2])).isoformat()
        except ValueError:
            return None
    return None


def _normalize_time(value) -> str | None:
    """統一成 HH:MM，接受 15:00、15:00:00、3pm、3:30 PM。"""
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?(?::\d{2})?\s*([ap]\.?m\.?)?", str(value).strip().lower())
    if not m:
        return None
    hour, minute = int(m[1]), int(m[2] or 0)
    if m[3]:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if m[3].startswith("p") else 0)
    if hour > 23 or minute > 59:
        return None
    return f"{hour:02d}:{minute:02d}"


def _normalize_duration(value) -> int | None:
    try:
        minutes = int(float(value))
    except (TypeError, ValueError):
        return None
    return minutes if 0 < minutes <= MAX_DURATION_MINUTES else None


def _normalize_selection(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return value if isinstance(value, int) else None


_NORMALIZERS = {
    "date": _normalize_date,
    "query_start": _normalize_date,
    "query_end": _normalize_date,
    "time": _normalize_time,
    "duration_minutes": _normalize_duration,
}


def _calendar_summary(slots: dict) -> str:
    duration = slots.get("duration_minutes") or 60
    return f"**{slots['title']}**｜{slots['date']} {slots['time']}（{duration} 分鐘）"


def step(state: DialogueState, nlu: dict, text: str = "") -> Action:
    act = nlu.get("act") or "other"
    nlu_intent = nlu.get("intent")
    if nlu_intent not in REQUIRED_SLOTS:
        nlu_intent = None
    if act not in VALID_ACTS:
        # LLM 偶爾會把 intent 填進 act（例如 act="query"），依有沒有在進行中的任務判斷是新請求還是補充
        act = "inform" if nlu_intent and nlu_intent == state.intent else ("new_request" if nlu_intent else "other")

    if act == "cancel":
        had_task = state.intent is not None or bool(state.queue)
        state.reset_task()
        state.queue.clear()
        return Action("reply", "好，已取消。" if had_task else "目前沒有進行中的操作。")

    remaining = nlu.get("remaining_text")
    if isinstance(remaining, str) and remaining.strip():
        state.queue.append(remaining.strip())

    # 開新任務：明確的新請求，或目前沒有任務但聽得出意圖
    if nlu_intent and (act == "new_request" or state.intent is None or nlu_intent != state.intent):
        state.reset_task()
        state.intent = nlu_intent

    slots = nlu.get("slots")
    for key in NLU_SLOT_KEYS:
        value = slots.get(key) if isinstance(slots, dict) else None
        if value in (None, ""):
            continue
        if key in _NORMALIZERS:
            value = _NORMALIZERS[key](value)
            if value is None:
                continue
        state.slots[key] = value

    title = state.slots.get("title")
    if isinstance(title, str) and title.strip().lower() in GENERIC_TITLES.get(state.intent, set()):
        del state.slots["title"]

    # 正在問「要記什麼事情」而 NLU 什麼都沒抽到：使用者這句話本身就是答案
    filled_any = isinstance(slots, dict) and any(slots.get(k) not in (None, "") for k in NLU_SLOT_KEYS)
    if (state.awaiting == "slot:title" and not filled_any and text.strip()
            and act in ("inform", "other") and nlu.get("selection") is None):
        state.slots["title"] = text.strip()

    selection = _normalize_selection(nlu.get("selection"))
    if selection is not None and state.intent == "delete_calendar":
        if state.awaiting == "select" and selection == 0:
            state.reset_task()
            return Action("reply", "已取消刪除。")
        pool, source = (state.candidates, "list") if state.candidates else (state.last_results, "reference")
        if 1 <= selection <= len(pool):
            state.slots["target"] = pool[selection - 1]
            state.slots["target_source"] = source
            state.slots.setdefault("title", pool[selection - 1]["title"])
        elif pool:
            # 編號超出範圍：講清楚只有幾筆，保留任務讓使用者重選
            state.awaiting = "select" if source == "list" else "slot:title"
            return Action("ask", f"清單只有 {len(pool)} 筆，要刪第幾個？（回覆 0 或「取消」放棄）")

    if state.intent is None:
        if state.awaiting:
            return Action("reply", "我沒聽懂，可以再說一次嗎？（想放棄的話說「取消」）")
        return Action("reply", FALLBACK_REPLY)

    state.turns += 1

    if state.intent == "query":
        return Action("execute")

    if state.intent == "add_task":
        if state.missing_slots():
            return _ask_next_slot(state)
        return Action("execute")

    if state.intent == "add_calendar":
        if state.missing_slots():
            return _ask_next_slot(state)
        if state.awaiting == "confirm":
            if act == "affirm":
                return Action("execute")
            if act == "deny":
                return Action("reply", "要改哪裡？直接告訴我，例如「改成四點」或「改成兩小時」（不要了就說「取消」）。")
            # 確認階段又補了資訊（例如「改成四點」），重新確認一次
        elif state.turns == 1:
            # 一句話就講完整的維持原本行為：直接新增，不多問
            return Action("execute")
        state.awaiting = "confirm"
        return Action("confirm", f"確認新增這個行程嗎？\n{_calendar_summary(state.slots)}\n（回「好」新增，或直接說要改什麼）")

    if state.intent == "delete_calendar":
        target = state.slots.get("target")
        if target:
            # 從候選清單選數字本身就是確認；用「它」「第二個」指代的才再確認一次
            if state.slots.get("target_source") == "list":
                return Action("execute")
            if state.awaiting == "confirm":
                if act == "affirm":
                    return Action("execute")
                if act == "deny":
                    state.reset_task()
                    return Action("reply", "好，不刪。")
            state.awaiting = "confirm"
            return Action("confirm", f"確定要刪除 **{target['title']}**（{_short_time(target['start'])}）嗎？")
        if state.awaiting == "select":
            if act == "deny":
                state.reset_task()
                return Action("reply", "已取消刪除。")
            return Action("reply", "請回覆數字確認要刪除哪一筆（回覆 0 取消）。")
        if state.missing_slots():
            return _ask_next_slot(state)
        return Action("search_delete")

    return Action("reply", FALLBACK_REPLY)
