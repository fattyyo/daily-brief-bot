import asyncio
import logging
from datetime import datetime, timedelta

import discord
import config
import scheduler
import google_services
import claude_nlp
import dialogue
import message_builder
import matcha_monitor
from google_services import GoogleAuthExpiredError

MATCHA_TRIGGER_WORDS = {"抹茶庫存", "查抹茶", "抹茶補貨", "matcha", "matcha stock"}
AUTH_EXPIRED_REPLY = "⚠️ Google 授權已過期，需要手動重新登入才能修復（跑一次 `python3 auth_setup.py`），麻煩找人處理一下。"

# 每個頻道一份對話狀態（多輪補資訊、確認、指代上一輪結果）
_dialogues = dialogue.DialogueManager()
_channel_locks: dict[int, asyncio.Lock] = {}
MAX_QUEUED_PER_MESSAGE = 4

# 抹茶庫存監控連續失敗計數，達門檻才主動告警，避免每次瞬斷都吵你
_matcha_fail_count = 0
MATCHA_FAIL_ALERT_THRESHOLD = 3      # 連續失敗 3 次（約 30 分鐘）先提醒一次
MATCHA_FAIL_REMINDER_INTERVAL = 18   # 之後每再失敗 18 次（約 3 小時）才提醒一次，避免洗版

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)


async def send_morning_brief():
    channel = client.get_channel(config.DISCORD_CHANNEL_ID)
    if not channel:
        log.error("找不到 Discord 頻道 ID: %s", config.DISCORD_CHANNEL_ID)
        return
    try:
        today = datetime.now(config.LOCAL_TZ)
        today_str = today.strftime("%Y-%m-%d")
        is_monday = today.weekday() == 0

        if is_monday:
            week_end = (today + timedelta(days=6)).strftime("%Y-%m-%d")
            events = google_services.get_events_by_range(today_str, week_end)
        else:
            events = google_services.get_today_events()

        tasks = google_services.get_today_tasks()
        emails = google_services.get_important_emails()
        text = message_builder.build_morning_brief(events, tasks, emails, is_weekly=is_monday)
        await channel.send(text)
        log.info("早晨摘要已發送")
    except GoogleAuthExpiredError:
        log.error("發送早晨摘要失敗：Google 授權過期")
        await channel.send(AUTH_EXPIRED_REPLY)
    except Exception as e:
        log.error("發送早晨摘要失敗: %s", e)
        await channel.send("⚠️ 早晨摘要取得失敗，請稍後再試。")


async def send_matcha_alert():
    global _matcha_fail_count
    channel = client.get_channel(config.DISCORD_CHANNEL_ID)
    if not channel:
        log.error("找不到 Discord 頻道 ID: %s", config.DISCORD_CHANNEL_ID)
        return
    try:
        result = await matcha_monitor.check()
        _matcha_fail_count = 0
        restocked = result["restocked"]
        if restocked:
            await channel.send(message_builder.build_matcha_alert(restocked))
            log.info("抹茶補貨通知已發送：%s", [p["name"] for p in restocked])
        elif result["quiet_hours"] is not None:
            await channel.send(
                message_builder.build_matcha_idle_report(result["products"], result["quiet_hours"])
            )
            log.info("抹茶無補貨回報已發送（已 %.1f 小時沒補貨）", result["quiet_hours"])
    except Exception as e:
        _matcha_fail_count += 1
        log.error("檢查抹茶庫存失敗（連續第 %d 次）: %s", _matcha_fail_count, e)
        should_alert = _matcha_fail_count == MATCHA_FAIL_ALERT_THRESHOLD or (
            _matcha_fail_count > MATCHA_FAIL_ALERT_THRESHOLD
            and (_matcha_fail_count - MATCHA_FAIL_ALERT_THRESHOLD) % MATCHA_FAIL_REMINDER_INTERVAL == 0
        )
        if should_alert:
            await channel.send(
                f"⚠️ 抹茶庫存監控已經連續失敗 {_matcha_fail_count} 次，"
                f"可能是網站改版或被 Cloudflare 擋掉了，麻煩找人檢查一下（詳細錯誤看 bot.log）。"
            )


@client.event
async def on_ready():
    log.info("Bot 已上線：%s", client.user)
    scheduler.start(send_morning_brief, send_matcha_alert)


@client.event
async def on_message(message: discord.Message):
    if message.author == client.user:
        return
    if message.channel.id != config.DISCORD_CHANNEL_ID:
        return

    text = message.content.strip()
    if not text:
        return

    if text.lower() in MATCHA_TRIGGER_WORDS:
        async with message.channel.typing():
            try:
                products = await matcha_monitor.fetch_products()
                await message.reply(message_builder.build_matcha_status(products))
            except Exception as e:
                log.error("查詢抹茶庫存失敗: %s", e)
                await message.reply("⚠️ 查詢抹茶庫存失敗，請稍後再試。")
        return

    # 同一頻道的訊息排隊處理，避免連續兩句同時改同一份對話狀態
    lock = _channel_locks.setdefault(message.channel.id, asyncio.Lock())
    async with lock, message.channel.typing():
        reply = await _process_message(_dialogues.get(message.channel.id), text)
        await message.reply(reply)


async def _process_message(state: dialogue.DialogueState, text: str) -> str:
    replies = [await _handle_turn(state, text)]
    # 一句話裡還有其他請求：目前任務結束了就接著處理，需要追問的話就停下來等使用者
    while state.intent is None and state.queue and len(replies) < MAX_QUEUED_PER_MESSAGE:
        queued = state.queue.pop(0)
        replies.append(f"接著處理「{queued}」：\n" + await _handle_turn(state, queued))
    return "\n\n".join(replies)


async def _handle_turn(state: dialogue.DialogueState, text: str) -> str:
    try:
        if state.awaiting == "select" and text.isdigit():
            # 選候選清單的數字不用問 LLM
            nlu = {"act": "select", "intent": state.intent, "slots": {}, "selection": int(text)}
        else:
            try:
                nlu = await asyncio.to_thread(claude_nlp.parse_turn, text, state.for_nlu(), list(state.history))
            except claude_nlp.NLUQuotaExceeded as e:
                log.error("Groq 額度用完，%s 後恢復", e)
                wait = f"，大約 {e} 後恢復" if str(e) else ""
                return f"⚠️ 語意解析的免費額度（Groq 每日 token 上限）暫時用完了{wait}，晚點再試一次。"
            except Exception as e:
                log.error("NLU 解析失敗: %s", e)
                return "⚠️ 解析失敗，請稍後再試。"
        log.info("NLU：%s", nlu)

        action = dialogue.step(state, nlu, text)
        log.info("對話狀態：intent=%s awaiting=%s slots=%s → %s", state.intent, state.awaiting, state.slots, action.kind)

        if action.kind in ("execute", "search_delete"):
            reply = await _run_action(state, action)
        else:
            reply = action.text
    except Exception:
        # 任何沒預料到的錯都要回話，不然使用者在 Discord 只會看到 bot 沒反應
        log.exception("處理對話失敗：%r", text)
        state.reset_task()
        reply = "⚠️ 處理時出了點問題，已重置這次的操作，請再說一次。"

    state.add_turn("user", text)
    state.add_turn("bot", reply)
    return reply


async def _run_action(state: dialogue.DialogueState, action: dialogue.Action) -> str:
    """真正呼叫 Google API 的地方；成功後清掉任務，失敗時保留狀態讓使用者可以再回一次「好」重試。"""
    intent = state.intent
    slots = state.slots
    try:
        if action.kind == "search_delete":
            candidates = await asyncio.to_thread(google_services.find_matching_events, slots["title"])
            if not candidates:
                state.reset_task()
                return f"找不到「{slots['title']}」相關的行程，請確認名稱是否正確。"
            state.candidates = candidates
            state.awaiting = "select"
            return message_builder.build_delete_candidates(candidates)

        if intent == "add_calendar":
            dt = datetime.fromisoformat(f"{slots['date']}T{slots['time']}")
            duration = slots.get("duration_minutes") or 60
            created = await asyncio.to_thread(
                google_services.add_calendar_event, slots["title"], dt, slots.get("description", ""), duration
            )
            state.last_results = [{
                "id": created["id"],
                "title": created.get("summary", slots["title"]),
                "start": created["start"].get("dateTime", ""),
            }]
            state.reset_task()
            end = dt + timedelta(minutes=duration)
            return f"✅ 已加入行事曆：**{created.get('summary', '')}**（{dt.strftime('%m/%d %H:%M')}–{end.strftime('%H:%M')}）"

        if intent == "add_task":
            await asyncio.to_thread(google_services.add_task, slots["title"], slots.get("description", ""))
            state.reset_task()
            return f"✅ 已加入待辦：**{slots['title']}**"

        if intent == "delete_calendar":
            target = slots["target"]
            await asyncio.to_thread(google_services.delete_event_by_id, target["id"])
            state.last_results = [r for r in state.last_results if r["id"] != target["id"]]
            state.reset_task()
            return f"🗑️ 已刪除行事曆：**{target['title']}**（{message_builder.format_event_time(target['start'])}）"

        if intent == "query":
            today = datetime.now(config.LOCAL_TZ).strftime("%Y-%m-%d")
            start = slots.get("query_start") or today
            end = slots.get("query_end") or today
            events = await asyncio.to_thread(google_services.get_events_by_range, start, end)
            tasks = await asyncio.to_thread(google_services.get_today_tasks)
            # 記住查詢結果，之後「把第二個刪掉」才有對象
            state.last_results = events
            state.reset_task()
            label = f"{start}" if start == end else f"{start} ~ {end}"
            return message_builder.build_query_reply(events, tasks, label, numbered=True)

    except GoogleAuthExpiredError:
        log.error("%s 失敗：Google 授權過期", intent or action.kind)
        return AUTH_EXPIRED_REPLY
    except Exception as e:
        log.error("%s 失敗: %s", intent or action.kind, e)
        return "⚠️ 操作失敗，請稍後再試。（可以再回一次「好」重試，或說「取消」）"

    state.reset_task()
    return dialogue.FALLBACK_REPLY


if __name__ == "__main__":
    client.run(config.DISCORD_BOT_TOKEN)
