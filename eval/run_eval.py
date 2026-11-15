"""對話系統評估：用固定的測試對話跑完整流程（真的 NLU + dialogue policy + bot 執行邏輯），Google API 換成假的。

量測：
- Turn 層級（每句使用者訊息的第一次 NLU / policy 結果）
  act accuracy、intent accuracy、slot precision / recall / F1、selection accuracy、action accuracy
- Dialogue 層級
  task success rate（整段對話打出去的 Google API 呼叫跟預期完全一致）
- 成本：token 數、NLU 延遲

Groq 免費額度每天只有 20 萬 token，所以：
- NLU 回應會快取在 eval/.cache/，prompt 和輸入都沒變就不重打 API（--no-cache 強制重打）
- 可以用 --tag / --only 只跑一部分，--max-tokens 設上限，撞到 rate limit 會停下來並輸出已完成部分

用法（在 discord-bot/ 底下）：
  python3 eval/run_eval.py                       # 全部
  python3 eval/run_eval.py --tag coreference     # 只跑某類
  python3 eval/run_eval.py --only add_weekday -v # 單一對話，印出每一輪
  python3 eval/run_eval.py --model llama-3.3-70b-versatile --reasoning-effort none
"""
import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
BOT_DIR = EVAL_DIR.parent
sys.path.insert(0, str(BOT_DIR))
os.chdir(BOT_DIR)

import bot  # noqa: E402
import claude_nlp  # noqa: E402
import config  # noqa: E402
import dialogue  # noqa: E402
import google_services  # noqa: E402

CACHE_PATH = EVAL_DIR / ".cache" / "nlu_cache.json"
RESULTS_DIR = EVAL_DIR / "results"
DEFAULT_MODEL = "openai/gpt-oss-120b"
# description 是自由填寫的補充欄位，不列入 slot 評分
UNSCORED_SLOTS = {"description"}
# 每分鐘 token 上限（Groq 免費層 8k TPM）撞到時，等這麼久以內就等，超過代表是每日上限，直接停
MAX_RATE_LIMIT_WAIT_SECONDS = 120


def _retry_after_seconds(message: str) -> float | None:
    m = re.search(r"try again in (?:(\d+)h)?(?:(\d+)m(?!s))?(?:([\d.]+)s)?(?:([\d.]+)ms)?", message)
    if not m or not any(m.groups()):
        return None
    h, mins, s, ms = (float(g) if g else 0.0 for g in m.groups())
    return h * 3600 + mins * 60 + s + ms / 1000


# ---------------------------------------------------------------- Groq 呼叫：快取 + 計量

class QuotaExhausted(Exception):
    pass


class NLUClient:
    """包住 claude_nlp 用的 Groq client：可換模型、快取回應、記錄 token 和延遲。"""

    def __init__(self, model: str, reasoning_effort: str | None, use_cache: bool, max_tokens: int | None):
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.use_cache = use_cache
        self.max_tokens = max_tokens
        self.cache = json.loads(CACHE_PATH.read_text()) if CACHE_PATH.exists() else {}
        self.tokens_live = 0
        self.tokens_total = 0
        self.latencies = []
        self.calls_live = 0
        self.calls_cached = 0
        # bot._handle_turn 會把 NLU 的例外吃掉轉成回覆文字，所以額度用完要另外用旗標通知外層
        self.exhausted: str | None = None
        self._real_create = claude_nlp._client.chat.completions.create

    def create(self, **kwargs):
        kwargs["model"] = self.model
        if self.reasoning_effort:
            kwargs["reasoning_effort"] = self.reasoning_effort
        key = hashlib.sha256(json.dumps(kwargs, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

        if self.use_cache and key in self.cache:
            entry = self.cache[key]
            self.calls_cached += 1
        else:
            if self.max_tokens is not None and self.tokens_live >= self.max_tokens:
                self.exhausted = f"已達 --max-tokens 上限 {self.max_tokens}"
                raise QuotaExhausted(self.exhausted)
            response = self._call_with_retry(kwargs)
            start = self._last_start
            entry = {
                "content": response.choices[0].message.content,
                "tokens": response.usage.total_tokens if response.usage else 0,
                "latency": time.perf_counter() - start,
            }
            self.cache[key] = entry
            self.calls_live += 1
            self.tokens_live += entry["tokens"]
            self.latencies.append(entry["latency"])
        self.tokens_total += entry["tokens"]
        return _FakeResponse(entry["content"])

    def _call_with_retry(self, kwargs):
        while True:
            self._last_start = time.perf_counter()
            try:
                return self._real_create(**kwargs)
            except claude_nlp.RateLimitError as e:
                wait = _retry_after_seconds(str(e))
                if "per day" in str(e) or wait is None or wait > MAX_RATE_LIMIT_WAIT_SECONDS:
                    self.exhausted = str(e)
                    raise QuotaExhausted(self.exhausted) from e
                print(f"    （每分鐘 token 上限，等 {wait:.0f} 秒）", flush=True)
                time.sleep(wait + 1)

    def save_cache(self):
        CACHE_PATH.parent.mkdir(exist_ok=True)
        CACHE_PATH.write_text(json.dumps(self.cache, ensure_ascii=False))


class _FakeResponse:
    def __init__(self, content):
        message = type("Message", (), {"content": content})()
        self.choices = [type("Choice", (), {"message": message})()]


# ---------------------------------------------------------------- 假的 Google API

class FakeGoogle:
    def __init__(self, calendar: list[dict]):
        self.calendar = sorted(calendar, key=lambda e: e["start"])
        self.calls = []

    def install(self):
        google_services.get_events_by_range = self.get_events_by_range
        google_services.get_today_tasks = lambda: []
        google_services.add_calendar_event = self.add_calendar_event
        google_services.add_task = self.add_task
        google_services.find_matching_events = self.find_matching_events
        google_services.delete_event_by_id = self.delete_event_by_id

    def get_events_by_range(self, start, end):
        self.calls.append(["query", start, end])
        return [dict(e) for e in self.calendar if start <= e["start"][:10] <= end]

    def add_calendar_event(self, title, dt, description="", duration_minutes=60):
        self.calls.append(["add_calendar", title, dt.strftime("%Y-%m-%dT%H:%M"), duration_minutes])
        return {"id": "new", "summary": title, "start": {"dateTime": dt.isoformat()}}

    def add_task(self, title, description=""):
        self.calls.append(["add_task", title])
        return {}

    def find_matching_events(self, keyword, max_results=5):
        keyword = keyword.lower()
        return [dict(e) for e in self.calendar if keyword in e["title"].lower()][:max_results]

    def delete_event_by_id(self, event_id):
        self.calls.append(["delete", event_id])


# ---------------------------------------------------------------- 比對

def _norm(value):
    if isinstance(value, str):
        return " ".join(value.split()).lower()
    return value


def matches(gold, pred) -> bool:
    """gold 是陣列時代表任一個都算對；陣列裡的 null 代表「沒填也算對」。"""
    options = gold if isinstance(gold, list) else [gold]
    return any(_norm(o) == _norm(pred) for o in options)


def calls_match(expected: list, actual: list) -> bool:
    if len(expected) != len(actual):
        return False
    for exp, act in zip(expected, actual):
        if len(exp) != len(act) or not all(matches(e, a) for e, a in zip(exp, act)):
            return False
    return True


def normalize_pred_slots(slots) -> dict:
    """套用跟 dialogue.step 一樣的正規化，評的是 policy 實際會用到的值。"""
    if not isinstance(slots, dict):
        return {}
    out = {}
    for key in dialogue.NLU_SLOT_KEYS:
        value = slots.get(key)
        if value in (None, "") or key in UNSCORED_SLOTS:
            continue
        if key in dialogue._NORMALIZERS:
            value = dialogue._NORMALIZERS[key](value)
            if value is None:
                continue
        out[key] = value
    return out


def score_slots(gold: dict, pred: dict, state_before: dict) -> tuple[int, int, int, list[str]]:
    """回傳 (TP, FP, FN, 錯誤說明)。重述 state 裡已經有的同樣值不算 FP。"""
    tp = fp = fn = 0
    errors = []
    for key, gold_value in gold.items():
        allows_empty = isinstance(gold_value, list) and None in gold_value
        if key in pred:
            if matches(gold_value, pred[key]):
                tp += 1
            else:
                fp += 1
                fn += 0 if allows_empty else 1
                errors.append(f"{key}: 預期 {gold_value!r}，得到 {pred[key]!r}")
        elif not allows_empty:
            fn += 1
            errors.append(f"{key}: 預期 {gold_value!r}，沒抽到")
    for key, value in pred.items():
        if key not in gold and state_before.get(key) != value:
            fp += 1
            errors.append(f"{key}: 多抽了 {value!r}")
    return tp, fp, fn, errors


# ---------------------------------------------------------------- 執行

class TurnRecorder:
    """攔截 parse_turn 和 dialogue.step，記下每句使用者訊息的第一次 NLU 結果和 policy 動作。"""

    def __init__(self, now: datetime):
        self.now = now
        self.records = []
        self._parse = claude_nlp.parse_turn
        self._step = dialogue.step

    def install(self):
        claude_nlp.parse_turn = self.parse_turn
        dialogue.step = self.step

    def parse_turn(self, text, state, history, now=None):
        return self._parse(text, state, history, now=self.now)

    def step(self, state, nlu, text=""):
        state_before = dict(state.slots)
        action = self._step(state, nlu, text)
        self.records.append({"text": text, "nlu": nlu, "action": action.kind, "state_before": state_before,
                             "llm": not (nlu.get("act") == "select" and text.isdigit())})
        return action


async def run_dialogue(dlg: dict, calendar: list, recorder: TurnRecorder, client: NLUClient, verbose: bool) -> dict:
    google = FakeGoogle(calendar)
    google.install()
    state = dialogue.DialogueState()
    turns = []
    for gold in dlg["turns"]:
        recorder.records = []
        reply = await bot._process_message(state, gold["user"])
        if client.exhausted:
            # 這段對話沒跑完，不能算分
            raise QuotaExhausted(client.exhausted)
        first = recorder.records[0] if recorder.records else None
        turns.append({"gold": gold, "record": first, "reply": reply})
        if verbose:
            print(f"    你：{gold['user']}\n    Bot：{reply}\n")
    return {"id": dlg["id"], "tags": dlg["tags"], "turns": turns, "calls": google.calls,
            "expected_calls": dlg["expected_calls"],
            "success": calls_match(dlg["expected_calls"], google.calls)}


def evaluate(results: list[dict]) -> dict:
    counts = defaultdict(lambda: [0, 0])  # metric -> [correct, total]
    tp = fp = fn = 0
    failures = []
    for res in results:
        dlg_errors = []
        for i, turn in enumerate(res["turns"], 1):
            gold, rec = turn["gold"], turn["record"]
            errs = []
            if rec is None:
                errs.append("沒有產生任何 policy 動作")
                counts["action"][1] += 1
            else:
                ok = rec["action"] == gold["action"]
                counts["action"][0] += ok
                counts["action"][1] += 1
                if not ok:
                    errs.append(f"action: 預期 {gold['action']}，得到 {rec['action']}")
            if rec is not None and rec["llm"]:
                nlu = rec["nlu"]
                if "act" in gold:
                    ok = matches(gold["act"], nlu.get("act"))
                    counts["act"][0] += ok
                    counts["act"][1] += 1
                    if not ok:
                        errs.append(f"act: 預期 {gold['act']}，得到 {nlu.get('act')}")
                if "intent" in gold:
                    pred_intent = nlu.get("intent")
                    ok = matches(gold["intent"], pred_intent)
                    counts["intent"][0] += ok
                    counts["intent"][1] += 1
                    if not ok:
                        errs.append(f"intent: 預期 {gold['intent']}，得到 {pred_intent}")
                if "slots" in gold:
                    t, p, n, slot_errs = score_slots(gold["slots"], normalize_pred_slots(nlu.get("slots")),
                                                     rec["state_before"])
                    tp, fp, fn = tp + t, fp + p, fn + n
                    errs += slot_errs
                gold_sel = gold.get("selection")
                pred_sel = dialogue._normalize_selection(nlu.get("selection"))
                if gold_sel is not None or pred_sel is not None:
                    ok = gold_sel == pred_sel
                    counts["selection"][0] += ok
                    counts["selection"][1] += 1
                    if not ok:
                        errs.append(f"selection: 預期 {gold_sel}，得到 {pred_sel}")
            if errs:
                dlg_errors.append({"turn": i, "user": gold["user"], "errors": errs, "reply": turn["reply"]})
        counts["task_success"][0] += res["success"]
        counts["task_success"][1] += 1
        if not res["success"] or dlg_errors:
            failures.append({"id": res["id"], "success": res["success"], "turn_errors": dlg_errors,
                             "expected_calls": res["expected_calls"], "calls": res["calls"]})

    precision = tp / (tp + fp) if tp + fp else 1.0
    recall = tp / (tp + fn) if tp + fn else 1.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    metrics = {k: {"correct": c, "total": t, "rate": c / t if t else None} for k, (c, t) in counts.items()}
    metrics["slot"] = {"precision": precision, "recall": recall, "f1": f1, "tp": tp, "fp": fp, "fn": fn}

    by_tag = defaultdict(lambda: [0, 0])
    for res in results:
        for tag in res["tags"]:
            by_tag[tag][0] += res["success"]
            by_tag[tag][1] += 1
    return {"metrics": metrics, "by_tag": {k: {"success": s, "total": t} for k, (s, t) in sorted(by_tag.items())},
            "failures": failures}


def _git_commit() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, cwd=BOT_DIR)
        dirty = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True, cwd=BOT_DIR).stdout
        return out.stdout.strip() + ("-dirty" if dirty.strip() else "")
    except OSError:
        return "unknown"


def _pct(m):
    return f"{m['rate']:.1%} ({m['correct']}/{m['total']})" if m.get("total") else "—"


def print_report(report: dict, client: NLUClient, skipped: list[str]):
    m = report["metrics"]
    print("\n" + "=" * 60)
    print(f"模型：{client.model}" + (f"（reasoning_effort={client.reasoning_effort}）" if client.reasoning_effort else ""))
    print("=" * 60)
    print(f"Task success rate   {_pct(m['task_success'])}")
    print(f"Action accuracy     {_pct(m['action'])}")
    print(f"Act accuracy        {_pct(m.get('act', {}))}")
    print(f"Intent accuracy     {_pct(m.get('intent', {}))}")
    s = m["slot"]
    print(f"Slot P / R / F1     {s['precision']:.1%} / {s['recall']:.1%} / {s['f1']:.3f}  (TP={s['tp']} FP={s['fp']} FN={s['fn']})")
    print(f"Selection accuracy  {_pct(m.get('selection', {}))}")
    print("-" * 60)
    lat = client.latencies
    avg_lat = f"{sum(lat) / len(lat):.2f}s" if lat else "—（全部來自快取）"
    print(f"NLU 呼叫：{client.calls_live} 次實打 + {client.calls_cached} 次快取｜平均延遲 {avg_lat}")
    print(f"Token：本次實際消耗 {client.tokens_live:,}｜整份測試等價 {client.tokens_total:,}")
    print("-" * 60)
    print("各類別 task success：")
    for tag, v in report["by_tag"].items():
        print(f"  {tag:<16} {v['success']}/{v['total']}")
    if skipped:
        print(f"\n⚠️  額度不足，{len(skipped)} 段沒跑：{', '.join(skipped)}")
    if report["failures"]:
        print("\n" + "-" * 60 + "\n錯誤明細：")
        for f in report["failures"]:
            print(f"\n  ✗ {f['id']}" + ("" if f["success"] else "（task 失敗）"))
            for te in f["turn_errors"]:
                print(f"    第 {te['turn']} 句「{te['user']}」")
                for e in te["errors"]:
                    print(f"      - {e}")
            if not f["success"]:
                print(f"    預期呼叫：{f['expected_calls']}")
                print(f"    實際呼叫：{f['calls']}")


async def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--reasoning-effort", choices=["none", "low", "medium", "high"])
    parser.add_argument("--tag", action="append", help="只跑有這個 tag 的對話（可重複）")
    parser.add_argument("--only", action="append", help="只跑這個 id 的對話（可重複）")
    parser.add_argument("--max-tokens", type=int, help="本次最多實際消耗多少 token")
    parser.add_argument("--no-cache", action="store_true", help="不用快取，全部重打 API")
    parser.add_argument("-v", "--verbose", action="store_true", help="印出每一輪對話")
    args = parser.parse_args()

    logging.disable(logging.CRITICAL)
    data = json.loads((EVAL_DIR / "dialogues.json").read_text())
    now = datetime.fromisoformat(data["reference_now"]).replace(tzinfo=config.LOCAL_TZ)
    dialogues = [d for d in data["dialogues"]
                 if (not args.only or d["id"] in args.only)
                 and (not args.tag or set(args.tag) & set(d["tags"]))]
    if not dialogues:
        sys.exit("沒有符合條件的對話")

    client = NLUClient(args.model, args.reasoning_effort, not args.no_cache, args.max_tokens)
    claude_nlp._client.chat.completions.create = client.create
    recorder = TurnRecorder(now)
    recorder.install()

    results, skipped = [], []
    for i, dlg in enumerate(dialogues, 1):
        if skipped:
            skipped.append(dlg["id"])
            continue
        print(f"[{i}/{len(dialogues)}] {dlg['id']}", flush=True)
        try:
            res = await run_dialogue(dlg, data["calendar"], recorder, client, args.verbose)
        except QuotaExhausted as e:
            print(f"  ⚠️ 停止：{str(e)[:120]}")
            skipped.append(dlg["id"])
            continue
        finally:
            client.save_cache()
        results.append(res)
        print(f"  {'✓' if res['success'] else '✗'}", flush=True)

    if not results:
        sys.exit("一段都沒跑完（額度不足？）")
    report = evaluate(results)
    print_report(report, client, skipped)

    RESULTS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = RESULTS_DIR / f"{stamp}_{args.model.replace('/', '_')}.json"
    out.write_text(json.dumps({
        "timestamp": stamp, "model": args.model, "reasoning_effort": args.reasoning_effort,
        "commit": _git_commit(), "n_dialogues": len(results), "skipped": skipped,
        "tokens_live": client.tokens_live, "tokens_total": client.tokens_total,
        **report,
    }, ensure_ascii=False, indent=2))
    print(f"\n結果已存到 {out.relative_to(BOT_DIR)}")


if __name__ == "__main__":
    asyncio.run(main())
