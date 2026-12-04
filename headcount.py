"""매월 둘째 영업일(일본 기준) 관심 종목 '후생연금 피보험자 수'(=본사 법인 직원 수 근사) 지수 차트 PDF → 내 텔레그램(관리 채팅).

자료: companydata.tsujigawa.com/financial/{종목코드}/ 의 월별 被保険者数 표(일본연금기구 適用事業所 검색 시스템 집계, 최근 30개월).
 - 연결 직원 수가 아니라 상장 법인 단체(単体)의 후생연금 가입자 수. 자회사 인원은 빠지고, 지주회사는 매우 작게 나옴.
 - 달마다 받아 headcount_state.json(state 브랜치)에 쌓아 두므로 시간이 지나면 30개월보다 긴 시계열이 됨.
관심 종목: morning.watch_codes() = japan stock 봇 내 구독 + 도쿄 증시 보드 워치리스트.

환경변수: TELEGRAM_BOT_TOKEN, TELEGRAM_ADMIN_CHAT_ID(없으면 TELEGRAM_CHAT_ID), WATCH_KEY
선택: HEADCOUNT_CHAT_ID(받는 채널을 따로 지정), HEADCOUNT_BOT_TOKEN(그 채널에 올릴 봇이 다를 때)
선택: HEADCOUNT_NOW=1(날짜·중복 확인 없이 지금 발송), DRY_RUN=1(보내지 않고 headcount.pdf 저장), HEADCOUNT_CODES="3697,6200"(시험용 종목 지정)
실행: python headcount.py   → 이번 달 둘째 영업일이 됐고 아직 안 보냈으면 만들어 보냄(그 뒤 며칠은 놓친 날 보충)
"""
import base64
import glob
import html as H
import importlib.util
import io
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone

import requests

JST = timezone(timedelta(hours=9))
DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(DIR, "headcount_state.json")
DRY_RUN = os.getenv("DRY_RUN") == "1"
FORCE = os.getenv("HEADCOUNT_NOW") == "1"
SRC = "https://companydata.tsujigawa.com/financial/{}/"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"}
WINDOW = 12      # 지수 기준 = 최신 월의 12개월 전(자료가 짧으면 가장 오래된 달). 2026-12-04: 24개월 → 12개월
CATCHUP_DAYS = 6  # 둘째 영업일을 놓쳤으면 그 뒤 며칠 안에 보충 발송


# ───────── 날짜: 일본 영업일 ─────────
def jp_holiday(d):
    if d.weekday() >= 5 or (d.month, d.day) in ((12, 31), (1, 1), (1, 2), (1, 3)):
        return True
    try:
        import jpholiday
        return bool(jpholiday.is_holiday(d))
    except Exception:
        return False   # 라이브러리가 없으면 주말·연말연시만 뺌


def nth_bizday(y, m, n=2):
    d, k = date(y, m, 1), 0
    while True:
        if not jp_holiday(d):
            k += 1
            if k == n:
                return d
        d += timedelta(days=1)


def ym_add(ym, k):
    y, m = int(ym[:4]), int(ym[5:7])
    t = y * 12 + (m - 1) + k
    return f"{t // 12:04d}-{t % 12 + 1:02d}"


# ───────── 상태 ─────────
def load_state():
    try:
        s = json.load(open(STATE_PATH, encoding="utf-8"))
    except Exception:
        s = {}
    s.setdefault("sent", "")     # 마지막으로 보낸 달(YYYY-MM)
    s.setdefault("hist", {})     # {코드: {YYYY-MM: 인원}}
    return s


def save_state(s):
    json.dump(s, open(STATE_PATH, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))


# ───────── 수집 ─────────
def fetch(code):
    """종목 페이지 → ({YYYY-MM: 피보험자 수}, 유가증권보고서 연결 직원 수 또는 None). 자료 없으면 ({}, None), 일시 장애면 None"""
    for i in range(3):
        try:
            r = requests.get(SRC.format(code), headers=UA, timeout=40)
            if r.status_code == 404:
                return {}, None
            if r.status_code == 200:
                break
        except Exception as ex:
            print(f"[warn] {code} 요청 실패({i + 1}): {ex}", file=sys.stderr)
        time.sleep(4 * (i + 1))
    else:
        return None   # 일시 장애(자료 없음과 구분)
    out = {}
    for t in re.findall(r"<table[^>]*>.*?</table>", r.text, flags=re.S):
        if "被保険者数" not in t:
            continue
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", t, flags=re.S):
            c = [re.sub(r"<[^>]+>", "", x).strip() for x in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, flags=re.S)]
            if len(c) >= 2 and re.fullmatch(r"\d{4}-\d{2}", c[0]):
                n = re.sub(r"[^\d]", "", c[1])
                if n and not (len(c) >= 4 and "全喪" in c[3]):
                    out[c[0]] = int(n)
    txt = re.sub(r"<[^>]+>", " ", r.text)
    m = re.search(r"従業員数（有報[^）]*連結[^）]*）\s*([\d,]+)", txt) or re.search(r"従業員数（有報[^）]*）\s*([\d,]+)", txt)
    return out, (int(m.group(1).replace(",", "")) if m else None)


def collect(codes, state):
    miss, fail = [], []
    for i, c in enumerate(codes):
        got = fetch(c)
        if got is None:
            fail.append(c)
        elif not got[0]:
            miss.append(c)
        else:
            state["hist"].setdefault(c, {}).update(got[0])   # 새로 받은 값으로 덮어씀(사이트가 과거 값을 고치면 반영)
            if got[1]:
                state.setdefault("emp", {})[c] = got[1]
        if i + 1 < len(codes):
            time.sleep(1.3)   # 사이트 부담 줄이기
    return miss, fail


# ───────── 계산 ─────────
def series(h):
    """{YYYY-MM: n} → 최신 월 기준 최근 WINDOW+1개월 [(ym, n)] (빈 달은 건너뜀)"""
    if not h:
        return []
    last = max(h)
    lo = ym_add(last, -WINDOW)
    return [(k, h[k]) for k in sorted(h) if k >= lo and h[k] > 0]


def chg(h, last, k):
    a, b = h.get(last), h.get(ym_add(last, -k))
    return (a / b - 1) * 100 if a and b else None


def summarize(code, h, names, secs, emp=None):
    s = series(h)
    if len(s) < 2:
        return None
    last, n = s[-1]
    nm = names.get(code) or {}
    return {"code": code, "ko": nm.get("ko") or nm.get("jp") or code, "sec": secs.get(code, "기타"),
            "last": last, "n": n, "base": s[0], "idx": [(k, v / s[0][1] * 100) for k, v in s],
            "m1": chg(h, last, 1), "d1": (n - h[ym_add(last, -1)] if h.get(ym_add(last, -1)) else None), "y1": chg(h, last, 12), "tot": (n / s[0][1] - 1) * 100,
            "emp": emp, "cov": (n / emp * 100 if emp else None)}


def caution(r):
    """단체 인원이 연결의 일부뿐이거나(지주회사 등) 조직 개편으로 값이 튄 종목 → 비교 차트에서 빼고 '주의' 표시"""
    if r["cov"] is not None and r["cov"] < 30:
        return f"연결 직원의 {r['cov']:.0f}%만 반영"
    if r["n"] < 100:
        return "인원 100명 미만(지주회사 가능성)"
    if r["y1"] is not None and abs(r["y1"]) > 80:
        return "전년 대비 급변(조직 개편 가능성)"
    return ""


# ───────── 차트 ─────────
def _mpl():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager as fm
    sp = importlib.util.find_spec("koreanize_matplotlib")
    for f in glob.glob(os.path.join((sp.submodule_search_locations or [""])[0], "fonts", "*.ttf")) if sp else []:
        fm.fontManager.addfont(f)
    if sp:
        plt.rcParams["font.family"] = "NanumGothic"
    plt.rcParams["axes.unicode_minus"] = False
    return plt


def _uri(fig, plt):
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor="white")
    plt.close(fig)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def _xt(ax, yms):
    """x축: 분기 첫 달(1·4·7·10월)만 표시"""
    pos = [i for i, k in enumerate(yms) if k[5:] in ("01", "04", "07", "10")]
    ax.set_xticks(pos)
    ax.set_xticklabels([yms[i][2:].replace("-", ".") for i in pos])


def chart_one(r):
    plt = _mpl()
    yms = [k for k, _ in r["idx"]]
    v = [x for _, x in r["idx"]]
    up = v[-1] >= 100
    col = "#cf2f3f" if up else "#2360c4"
    fig, ax = plt.subplots(figsize=(4.6, 3.05), dpi=150)
    ax.axhline(100, color="#aaa", lw=0.8, ls="--")
    ax.plot(range(len(v)), v, color=col, lw=2.2)
    ax.scatter([len(v) - 1], [v[-1]], color=col, s=26, zorder=3)
    ax.annotate(f"{v[-1]:.0f}", (len(v) - 1, v[-1]), xytext=(6, 0), textcoords="offset points", va="center",
                fontsize=11.5, fontweight="bold", color=col)
    y1 = "" if r["y1"] is None else f"  전년 대비 {r['y1']:+.1f}%"
    ax.set_title(f"{r['ko']} ({r['code']})", loc="left", fontsize=12.5, fontweight="bold", color="#111", pad=18)
    ax.text(0, 1.03, f"{r['n']:,}명 ({r['last'][2:].replace('-', '.')}){y1}", transform=ax.transAxes, fontsize=9.8, color="#555")
    if caution(r):
        ax.text(0.01, 0.94, "주의: " + caution(r), transform=ax.transAxes, fontsize=9, color="#b36b00", va="top")
    from matplotlib.ticker import MaxNLocator
    ax.yaxis.set_major_locator(MaxNLocator(nbins=5, integer=True))
    lo, hi = min(v + [100]), max(v + [100])
    pad = max((hi - lo) * 0.15, 1.5)
    ax.set_ylim(lo - pad, hi + pad)
    ax.set_xlim(-0.5, len(v) - 1 + max(2.6, len(v) * 0.12))
    _xt(ax, yms)
    for s in ("top", "right", "left"):
        ax.spines[s].set_visible(False)
    ax.spines["bottom"].set_color("#ccc")
    ax.tick_params(labelsize=9.5, length=0)
    ax.grid(axis="y", color="#eee")
    ax.set_axisbelow(True)
    fig.tight_layout()
    return _uri(fig, plt)


def chart_multi(rows, title):
    """여러 종목 지수를 한 그림에(상위·하위 비교용)"""
    plt = _mpl()
    pal = ["#cf2f3f", "#2360c4", "#1a9a6c", "#e08a00", "#7a52c7", "#d2468b", "#3b8ea5", "#8a6d3b", "#555555", "#a3b100"]
    yms = sorted({k for r in rows for k, _ in r["idx"]})
    fig, ax = plt.subplots(figsize=(9.4, 4.6), dpi=150)
    ax.axhline(100, color="#aaa", lw=0.8, ls="--")
    ends = []
    for i, r in enumerate(rows):
        d = dict(r["idx"])
        xs = [j for j, k in enumerate(yms) if k in d]
        ax.plot(xs, [d[yms[j]] for j in xs], color=pal[i % 10], lw=2, ls=("-", "--", "-.")[i // 10 % 3])
        ends.append([d[yms[xs[-1]]], r, pal[i % 10]])
    ends.sort(key=lambda e: e[0])   # 오른쪽 이름표가 겹치지 않게 간격 벌리기
    allv = [v for r in rows for _, v in r["idx"]] + [100]
    lo, hi = min(allv), max(allv)
    gap = (hi - lo) * 0.062 or 1
    y = None
    for e in ends:
        y = e[0] if y is None else max(e[0], y + gap)
        ax.text(len(yms) - 0.4, y, f"{e[1]['ko']} {e[0]:.0f}", fontsize=9.6, color=e[2], va="center", fontweight="bold")
    ax.set_ylim(lo - gap, max(hi, y) + gap)
    ax.set_xlim(-0.5, len(yms) - 1 + len(yms) * 0.33)
    _xt(ax, yms)
    ax.set_title(title, loc="left", fontsize=13, fontweight="bold", color="#111")
    for s in ("top", "right", "left"):
        ax.spines[s].set_visible(False)
    ax.spines["bottom"].set_color("#ccc")
    ax.tick_params(labelsize=10, length=0)
    ax.grid(axis="y", color="#eee")
    ax.set_axisbelow(True)
    fig.tight_layout()
    return _uri(fig, plt)


# ───────── PDF ─────────
def font_css():
    sp = importlib.util.find_spec("koreanize_matplotlib")
    d = (sp.submodule_search_locations or [""])[0] if sp else ""
    reg, bold = os.path.join(d, "fonts", "NanumGothic.ttf"), os.path.join(d, "fonts", "NanumGothicBold.ttf")
    return (f"@font-face{{font-family:'NG';src:url('file://{reg}');font-weight:400}}"
            f"@font-face{{font-family:'NG';src:url('file://{bold}');font-weight:700}}")


def pct(v, d=1):
    if v is None:
        return "<td class='na'>–</td>"
    return f"<td class='{'up' if v > 0 else 'dn' if v < 0 else ''}'>{v:+.{d}f}%</td>"


def num(v):
    if v is None:
        return "<td class='na'>–</td>"
    return f"<td class='{'up' if v > 0 else 'dn' if v < 0 else ''}'>{v:+,}</td>" if v else "<td>0</td>"


def build_pdf(rows, miss, fail, stale, month):
    from weasyprint import HTML
    e = H.escape
    by_y = sorted([r for r in rows if r["y1"] is not None], key=lambda r: -r["y1"])
    clean = [r for r in by_y if not caution(r)]
    k = min(8, len(clean) // 2) if len(clean) >= 12 else len(clean)
    top, bot = clean[:k], clean[len(clean) - k:][::-1]
    parts = [f"<h1>관심 종목 직원 수 지수 <span>{month[:4]}년 {int(month[5:])}월</span></h1>",
             "<p class='lead'>후생연금 피보험자 수(상장 법인 단체 기준)를 12개월 전 = 100으로 지수화했습니다. "
             "연결 직원 수가 아니며 자회사 인원은 빠집니다. 지주회사·사업 자회사 체제인 종목은 실제 인력 흐름과 다를 수 있습니다.</p>"]
    if len(clean) >= 12:
        parts.append(f"<img class='wide' src='{chart_multi(top, '전년 대비 증가율 상위 (주의 종목 제외)')}'>")
        parts.append(f"<img class='wide' src='{chart_multi(bot, '전년 대비 증가율 하위 (주의 종목 제외)')}'>")
    elif len(clean) >= 2:
        parts.append(f"<img class='wide' src='{chart_multi(clean, '종목별 지수 (주의 종목 제외)')}'>")
    # 요약 표(전년 대비 큰 순, 없는 종목은 뒤)
    order = (clean + sorted([r for r in rows if r["y1"] is None and not caution(r)], key=lambda r: -r["tot"])
             + sorted([r for r in rows if caution(r)], key=lambda r: -(r["y1"] if r["y1"] is not None else r["tot"])))
    parts.append("<h2>한눈에 보기 <span>전년 대비 증가율 큰 순 · '주의' 종목은 아래쪽</span></h2><table class='sum'><tr><th>종목</th><th>업종</th><th>최신 월</th><th>인원</th>"
                 "<th>전월 대비(명)</th><th>전월 대비</th><th>전년 대비</th><th>지수</th><th>연결 대비</th></tr>")
    for r in order:
        old = (" <span class='old'>미갱신</span>" if r["code"] in stale else "") + (" <span class='old'>주의</span>" if caution(r) else "")
        cov = "<td class='na'>–</td>" if r["cov"] is None else f"<td>{r['cov']:.0f}%</td>"
        parts.append(f"<tr><td class='nm'>{e(r['ko'])} <span class='cd'>{r['code']}</span>{old}</td><td class='sc'>{e(r['sec'])}</td>"
                     f"<td>{r['last'][2:].replace('-', '.')}</td><td>{r['n']:,}</td>{num(r['d1'])}{pct(r['m1'])}{pct(r['y1'])}"
                     f"<td>{r['idx'][-1][1]:.0f}</td>{cov}</tr>")
    parts.append("</table>")
    # 업종별 개별 차트
    secs = {}
    for r in rows:
        secs.setdefault(r["sec"], []).append(r)
    first = True
    for sec in sorted(secs, key=lambda s: (-len(secs[s]), s)):
        g = sorted(secs[sec], key=lambda r: -(r["y1"] if r["y1"] is not None else r["tot"]))
        parts.append(f"<h2 class='{'brk' if first else ''}'>{e(sec)} <span>{len(g)}종목</span></h2><div class='grid'>"
                     + "".join(f"<img src='{chart_one(r)}'>" for r in g) + "</div>")
        first = False
    notes = []
    if miss:
        notes.append("자료 없음(사이트에 피보험자 수가 없는 종목): " + ", ".join(miss))
    if fail:
        notes.append("이번에 받지 못함(일시 오류, 다음 달 다시 시도): " + ", ".join(fail))
    notes.append("출처: companydata.tsujigawa.com(일본연금기구 적용 사업소 검색 시스템 집계). 지수 기준월은 종목별로 자료가 시작되는 달에 따라 다를 수 있습니다. "
                 "'미갱신'은 최신 월 자료가 아직 올라오지 않은 종목입니다. "
                 "'연결 대비'는 이 피보험자 수가 회사 그룹 전체 직원(유가증권보고서 연결 직원 수)의 몇 %인지입니다. 낮을수록 자회사에 인력이 많아 이 지표가 회사 전체를 대표하지 못합니다. "
                 "'주의'는 연결 대비 30% 미만, 100명 미만, 전년 대비 ±80% 초과 종목입니다.")
    parts.append("<div class='note'>" + "<br>".join(e(n) for n in notes) + "</div>")
    css = font_css() + """
@page{size:A4;margin:13mm 12mm 13mm}
body{font-family:'NG',sans-serif;font-size:10pt;color:#1a1a1a;line-height:1.5}
h1{font-size:19pt;margin:0 0 4pt}h1 span{font-size:12pt;color:#666;font-weight:400;margin-left:6pt}
h2{font-size:13.5pt;margin:14pt 0 6pt;border-bottom:1.2pt solid #222;padding-bottom:3pt}h2 span{font-size:9.5pt;color:#777;font-weight:400;margin-left:5pt}
h2.brk{page-break-before:always;margin-top:0}
.lead{color:#555;font-size:9.6pt;margin:0 0 8pt}
img.wide{width:100%;margin:2pt 0 6pt}
.grid img{width:49.4%;margin:0 0 4pt;page-break-inside:avoid}
table.sum{width:100%;border-collapse:collapse;font-size:9.4pt}
table.sum th{background:#f1f3f6;text-align:right;padding:4pt 4pt;border-bottom:1pt solid #999;white-space:nowrap;font-size:8.8pt}
table.sum th:nth-child(1),table.sum th:nth-child(2){text-align:left}
table.sum td{text-align:right;padding:3.4pt 5pt;border-bottom:.4pt solid #ddd}
table.sum td.nm,table.sum td.sc{text-align:left}td.sc{color:#666;font-size:8.6pt;white-space:nowrap}
.cd{color:#888;font-size:8.4pt}.old{color:#b36b00;font-size:8pt}
td.up{color:#cf2f3f}td.dn{color:#2360c4}td.na{color:#aaa}
tr{page-break-inside:avoid}
.note{margin-top:12pt;font-size:8.8pt;color:#666;border-top:.6pt solid #ccc;padding-top:6pt}
"""
    return HTML(string=f"<html><head><meta charset='utf-8'><style>{css}</style></head><body>{''.join(parts)}</body></html>").write_pdf()


# ───────── 발송 ─────────
def caption(rows, month, n_all):
    by = sorted([r for r in rows if r["y1"] is not None and not caution(r)], key=lambda r: -r["y1"])
    f = lambda r: f"{H.escape(r['ko'])} {r['y1']:+.1f}%"
    out = [f"<b>관심 종목 직원 수 지수 · {month[:4]}년 {int(month[5:])}월</b>", f"후생연금 피보험자 수 기준, {len(rows)}/{n_all}종목"]
    if by:
        out.append("▲ 전년 대비 상위: " + ", ".join(f(r) for r in by[:5]))
        if len(by) > 5:
            out.append("▼ 하위: " + ", ".join(f(r) for r in by[-5:][::-1]))
    return "\n".join(out)


def send_pdf(pdf, cap, name):
    if DRY_RUN:
        open(os.path.join(DIR, "headcount.pdf"), "wb").write(pdf)
        print("──── PDF 저장(DRY_RUN) ────\n" + cap)
        return True
    # 받는 곳: HEADCOUNT_CHAT_ID(예: '일본 섭스택 + 주주서한' 채널)가 있으면 그곳, 없으면 내 채팅(관리 채팅), 그것도 없으면 뉴스 채널
    tok = os.getenv("HEADCOUNT_BOT_TOKEN") or os.environ["TELEGRAM_BOT_TOKEN"]   # 그 채널에 다른 봇으로 올릴 때만 HEADCOUNT_BOT_TOKEN
    chat = os.getenv("HEADCOUNT_CHAT_ID") or os.getenv("TELEGRAM_ADMIN_CHAT_ID") or os.environ["TELEGRAM_CHAT_ID"]
    for _ in range(3):
        r = requests.post(f"https://api.telegram.org/bot{tok}/sendDocument",
                          data={"chat_id": chat, "caption": cap[:1000], "parse_mode": "HTML"},
                          files={"document": (name, pdf, "application/pdf")}, timeout=120)
        if r.status_code == 200:
            return True
        if r.status_code == 429:
            time.sleep(r.json().get("parameters", {}).get("retry_after", 5) + 1)
            continue
        print(f"[warn] telegram {r.status_code} {r.text[:200]}", file=sys.stderr)
        return False
    return False


def main():
    today = datetime.now(JST).date()
    month = today.strftime("%Y-%m")
    state = load_state()
    due = nth_bizday(today.year, today.month, 2)
    if not FORCE:
        if state["sent"] == month:
            print(f"[info] {month} 분은 이미 보냄"); return 0
        if not (due <= today <= due + timedelta(days=CATCHUP_DAYS)):
            print(f"[info] 발송일 아님(이번 달 둘째 영업일 {due}, 오늘 {today})"); return 0
    env = [c.strip().upper() for c in os.getenv("HEADCOUNT_CODES", "").split(",") if c.strip()]
    names, secs = {}, {}
    if env:
        codes = env
    else:
        import morning
        codes = list(morning.watch_codes())
    try:
        import morning
        names, secs = morning.jp_names(), morning.jp_sector_of()
    except Exception as ex:
        print(f"[warn] 종목명·업종 읽기 실패: {ex}", file=sys.stderr)
    if not codes:
        print("[error] 관심 종목을 읽지 못함(WATCH_KEY 확인)", file=sys.stderr); return 1
    print(f"[info] 관심 종목 {len(codes)}개 수집 시작", file=sys.stderr)
    miss, fail = collect(codes, state)
    emp = state.get("emp") or {}
    rows = [r for r in (summarize(c, state["hist"].get(c) or {}, names, secs, emp.get(c)) for c in codes) if r]
    if not rows:
        print("[error] 차트로 만들 자료가 없음", file=sys.stderr); save_state(state); return 1
    newest = max(r["last"] for r in rows)
    stale = {r["code"] for r in rows if r["last"] < newest}
    lab = lambda c: f"{(names.get(c) or {}).get('ko') or c}({c})"
    pdf = build_pdf(rows, [lab(c) for c in miss], [lab(c) for c in fail], stale, newest)
    ok = send_pdf(pdf, caption(rows, newest, len(codes)), f"직원수지수_{newest}.pdf")
    if ok and not FORCE and not DRY_RUN:
        state["sent"] = month
    save_state(state)
    print(f"[info] {'발송 완료' if ok else '발송 실패'}: {len(rows)}종목, 자료 없음 {len(miss)}, 실패 {len(fail)}, 미갱신 {len(stale)}, 최신 월 {newest}", file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
