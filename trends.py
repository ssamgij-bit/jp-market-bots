"""토요일 14시(한국·일본 시각) 한국·일본·미국 주간 관심사 → 일본 뉴스+커뮤니티 채널(2026-11-19 요청)

커뮤니티봇 이어 달리기(community.yml)에서 매시 community.py 다음에 실행.
- 매 실행: 나라별 아이폰 무료 앱 순위를 하루 한 번 저장(다음 주 '급상승 앱' 비교 기준)
- 토요일 13:45 이후 첫 실행: 자료 수집 → Gemini로 한국어 번역·요약 → 14:00까지 기다렸다 채널에 발송(주 1회)
환경변수: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, GEMINI_API_KEY, 선택 YOUTUBE_API_KEY, TRENDS_NOW=1(지금 바로), DRY_RUN=1
"""
import json, os, re, sys, time
from datetime import datetime
import requests
import bot
import trends_weekly as TW

STATE_PATH = "community_state.json"
T0 = time.time()
COLLECT_MIN, GEMINI_MIN = 12, 20   # 시작 후 수집은 12분, Gemini는 20분까지(작업 한도 25분 안에 반드시 발송, 2026-11-19)
# 시험 발송(trends_test 버튼): 지금 바로, 관리자 개인 대화로만, 기록은 안 남김. 이어 달리기 중에는 무시(매시 반복 발송 방지)
TEST = os.getenv("TRENDS_TEST") == "1" and os.getenv("RELAY") != "1"
SCHEMA = {"type": "OBJECT", "properties": {
    "summary": {"type": "ARRAY", "items": {"type": "STRING"}},
    "items": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {"id": {"type": "STRING"}, "ko": {"type": "STRING"}, "why": {"type": "STRING"}, "cat": {"type": "STRING", "enum": ["부고", "스포츠", "연예", "정치·사회", "사건사고", "소비·제품", "기술·게임", "금융·투자", "기타"]}, "stocks": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {"ko": {"type": "STRING"}, "ticker": {"type": "STRING"}, "ex": {"type": "STRING"}, "local": {"type": "STRING"}}, "required": ["ko", "ticker", "ex"]}}}, "required": ["id", "ko", "cat"]}}},
    "required": ["summary", "items"]}

CROSS_SCHEMA = {"type": "OBJECT", "properties": {   # 맨 앞 '이번 주 관심사 핵심'(2026-11-22)
    "headline": {"type": "STRING"},
    "insights": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {"title": {"type": "STRING"}, "evidence": {"type": "STRING"}, "why": {"type": "STRING"},
        "so_what": {"type": "STRING"}, "durability": {"type": "STRING", "enum": ["지속", "일시적", "판단 보류"]}, "stocks": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {"ko": {"type": "STRING"}, "ticker": {"type": "STRING"}, "ex": {"type": "STRING"}, "local": {"type": "STRING"}}, "required": ["ko", "ticker", "ex"]}}},
        "required": ["title", "evidence", "why", "so_what", "durability"]}},
    "ideas": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {"idea": {"type": "STRING"}, "logic": {"type": "STRING"}, "check": {"type": "STRING"}, "risk": {"type": "STRING"}, "stocks": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {"ko": {"type": "STRING"}, "ticker": {"type": "STRING"}, "ex": {"type": "STRING"}, "local": {"type": "STRING"}}, "required": ["ko", "ticker", "ex"]}}}, "required": ["idea", "logic", "check", "risk"]}},
    "picks": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {"country": {"type": "STRING", "enum": ["한국", "일본", "미국"]}, "name": {"type": "STRING"}, "why": {"type": "STRING"}}, "required": ["country", "name", "why"]}}},
    "required": ["headline", "insights", "picks"]}

def log(*a): print("[trends]", *a, file=sys.stderr, flush=True)

def gem(state, schema=SCHEMA, need="items"):
    """Gemini JSON 호출. 혼잡(429·503)이면 다음 모델 → 한 바퀴 다 실패하면 잠시 쉬고 다시(시간 예산 안에서, 2026-11-22)"""
    def call(prompt):
        # 전용 키(TRENDS_GEMINI_KEY)를 먼저, 막히면 공용 키(GEMINI_API_KEY)로(2026-11-22: 뉴스봇과 같은 키를 써서 토요일 오후 429가 잦았음)
        keys = [k for k in dict.fromkeys([os.getenv("TRENDS_GEMINI_KEY", ""), os.getenv("GEMINI_API_KEY", "")]) if k]
        key = keys[0] if keys else ""
        body = {"contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.2, "maxOutputTokens": 32768, "responseMimeType": "application/json", "responseSchema": schema}}
        models = bot._order(state, bot.WRITE_MODELS + bot.TRIAGE_MODELS, bot.available_models(state, key))[:6]
        for rnd in range(3):
            for key, m in [(k, m) for k in keys for m in models]:
                left = T0 + GEMINI_MIN * 60 - time.time()
                if left < 30: log("gemini skip: 시간 초과"); return {}
                try:
                    r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent?key={key}", json=body, timeout=min(150, left))
                    if r.status_code != 200: log(m, r.status_code); continue
                    cand = (r.json().get("candidates") or [{}])[0]
                    txt = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", []) if not p.get("thought"))
                    if cand.get("finishReason") == "MAX_TOKENS": log(m, "응답이 출력 한도에서 잘림"); continue
                    out = bot.tidy(json.loads(re.sub(r"^```(?:json)?|```$", "", txt.strip()).strip()))
                    if isinstance(out, dict) and need in out:
                        log(m, "성공", "(전용 키)" if os.getenv("TRENDS_GEMINI_KEY") and key == keys[0] else "")
                        return out
                    log(m, "형식 다름")
                except Exception as e:
                    log(m, str(e)[:100])
            if T0 + GEMINI_MIN * 60 - time.time() > 90: log("gemini 전부 실패 → 30초 쉬고 다시"); time.sleep(30)
        return {}
    return call

def send(text, chat=None):
    if os.getenv("DRY_RUN") == "1": print(text); return True
    if TEST and not chat: text = "🧪 <b>[시험 발송]</b>\n" + text   # 관리자 대화가 없으면 채널로 가므로 시험임을 표시
    tok = os.environ["TELEGRAM_BOT_TOKEN"]
    chat = chat or (os.getenv("TELEGRAM_ADMIN_CHAT_ID") if TEST else None) or os.environ["TELEGRAM_CHAT_ID"]
    parts, buf = [], ""
    for line in text.split("\n"):
        if len(buf) + len(line) > 3800: parts.append(buf); buf = ""
        buf += line + "\n"
    parts.append(buf)
    ok = True
    for p in parts:
        for _ in range(3):
            r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", json={"chat_id": chat, "text": p, "parse_mode": "HTML", "disable_web_page_preview": True}, timeout=20)
            if r.status_code == 429: time.sleep(r.json().get("parameters", {}).get("retry_after", 5) + 1); continue
            ok = ok and r.status_code == 200
            if r.status_code != 200: log("telegram", r.status_code, r.text[:150])
            break
        time.sleep(1.2)
    return ok

def main():
    try: s = json.load(open(STATE_PATH, encoding="utf-8"))
    except Exception: s = {}
    s.setdefault("model", {"names": [], "checked": 0})
    ts = s.setdefault("trends", {})
    try: TW.snap_apps(ts)
    except Exception as e: log("app snapshot", e)
    now = datetime.now(bot.JST); wk = now.strftime("%G-%V")
    due = now.weekday() == 5 and (now.hour, now.minute) >= (13, 45) and ts.get("done") != wk
    if TEST: os.environ["TRENDS_NOW"] = "1"
    TW.DEADLINE[0] = T0 + COLLECT_MIN * 60
    # 토요일 12:50 회차에 무거운 수집(구글·유튜브 검색·위키·뉴스)을 미리 해 둠 → 13:50 회차는 번역·발송만(14:00 정각 발송, 2026-11-19)
    pre = ts.get("pre") or {}
    if now.weekday() == 5 and (12, 45) <= (now.hour, now.minute) < (13, 45) and ts.get("done") != wk and pre.get("wk") != wk and not TEST:
        pdata = TW.collect(ts, log=log)
        ts["pre"] = {"wk": wk, "at": time.time(), "data": pdata}
        log("미리 수집 완료")
        # 번역·이유도 미리(13:50 회차는 핵심 정리만 → Gemini 호출을 1시간 간격으로 나눠 혼잡을 피함, 2026-11-22)
        ts["pre"]["notes"] = {geo: TW.ai_notes(pdata[geo], gem(s)) for geo, *_ in TW.GEOS}
        log("미리 번역", {g: TW.chunk_stat(n) for g, n in ts["pre"]["notes"].items()})
    if due or os.getenv("TRENDS_NOW") == "1":
        from datetime import timedelta
        lab = f"{(now - timedelta(days=7)):%m/%d}~{(now - timedelta(days=1)):%m/%d}"
        if pre.get("wk") == wk and not TEST and all(pre.get("data", {}).get(g) for g, *_ in TW.GEOS):
            data = pre["data"]; log("미리 수집한 자료 사용")
        else:
            data = TW.collect(ts, log=log)
        data["JP"]["jptopics"] = TW.jp_topics((s.get("xweek") or []) + (s.get("nweek") or []))
        hist = ts.setdefault("hist", {})
        TW.mark_streaks(data, hist, wk)
        if os.getenv("TRENDS_NOW") != "1": TW.record_week(data, hist, wk)   # 시험 실행은 기록 안 함
        pn = pre.get("notes") if pre.get("wk") == wk and not TEST else {}
        notes = {}
        for geo, *_ in TW.GEOS:   # 미리 번역해 둔 게 온전하면 그대로, 빠진 나라만 다시
            n = (pn or {}).get(geo) or {}
            ok_, tot_ = TW.chunk_stat(n)
            notes[geo] = n if tot_ and ok_ == tot_ else TW.ai_notes(data[geo], gem(s))
        msgs = []   # 나라별 전체 목록은 보내지 않음 — 중요한 것만(2026-11-22 사용자 요청)
        rows = TW.cross_rows(data, notes)
        if rows and any(n.get("items") for n in notes.values()):   # 번역이 없으면 비교도 엉터리라 생략
            cross = gem(s, CROSS_SCHEMA, "insights")(TW.CROSS_PROMPT.format(rows="\n".join(rows)))
            if cross: msgs = TW.render_cross(cross, lab)   # 핵심 흐름 + 아이디어 + 나라별 알아둘 것(메시지 2~3개)
        if not msgs: msgs = [TW.render_brief(data, notes, lab)]   # 핵심 정리 실패 시 나라별 상위 5개만
        t14 = now.replace(hour=14, minute=0, second=0, microsecond=0)
        wait = (t14 - datetime.now(bot.JST)).total_seconds()
        if 0 < wait < 1200 and os.getenv("TRENDS_NOW") != "1": log(f"14:00까지 {wait:.0f}초 대기"); time.sleep(wait)
        if all(send(m) for m in msgs) and os.getenv("TRENDS_NOW") != "1": ts["done"] = wk; ts.pop("pre", None)
        log("발송", len(msgs))
        # 이상 알림(관리자): 나라별 구글·유튜브 검색이 둘 다 비었거나 번역이 전부 실패
        bad = [n for geo, n, *_ in TW.GEOS if data[geo].get("gweek") is None and data[geo].get("ysearch") is None]
        if not any(n.get("items") for n in notes.values()): bad.append("번역·분류(Gemini) 전부 실패")
        else:
            part = [f"{n} 번역 {TW.chunk_stat(notes[g])[0]}/{TW.chunk_stat(notes[g])[1]}" for g, n, *_ in TW.GEOS if TW.chunk_stat(notes[g])[0] < TW.chunk_stat(notes[g])[1]]
            bad += part
        if not any(m.startswith("💡") for m in msgs): bad.append("핵심 인사이트 메시지 실패")
        admin = os.getenv("TELEGRAM_ADMIN_CHAT_ID")
        if bad and admin and not TEST:
            send("⚠️ 주간 관심사 일부 실패: " + ", ".join(bad) + " — 발송은 됨, 로그 확인 필요", chat=admin)
    json.dump(s, open(STATE_PATH, "w", encoding="utf-8"), ensure_ascii=False)

if __name__ == "__main__":
    main()
