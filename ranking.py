"""値上がり上位を集める仕組み。

- 上場会社の一覧（業種つき）は JPX（日本取引所グループ）の公開ファイルから取得
- 株価は yfinance（Yahoo Finance）から取得。約20分遅れのデータ
"""

import io
import json
import logging
import re
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf

DATA_DIR = Path(__file__).parent / "data"
LIST_FILE = DATA_DIR / "companies.csv"
SHARES_FILE = DATA_DIR / "shares.csv"   # 会社ごとの株の数（時価総額＝株価×株の数 に使う）
SNAPSHOT_DIR = DATA_DIR / "snapshots"

JPX_PAGE = "https://www.jpx.co.jp/markets/statistics-equities/misc/01.html"
JST = ZoneInfo("Asia/Tokyo")

TOP_N = 100      # アプリに出す社数（記録には、どう絞っても足りるよう値上がりした会社をすべて残す）
KEEP_DAYS = 60   # 記録を残す日数（それより古い記録は消して、置き場所がいっぱいにならないようにする）
SHARES_PER_RUN = 150   # 1回の実行で株の数を集め直す社数（全社をいっぺんに集めると15分ほどかかるため少しずつ）
# ページの「売買代金で絞る」の選択肢（円）。0 は「除かない」
TRADING_VALUE_STEPS = [0, 10_000_000, 100_000_000, 1_000_000_000]
# アプリの「市場」と「時価総額」の絞り込み
MARKETS = ["プライム", "スタンダード", "グロース"]
MARKET_CAP_STEPS = [(0, 10_000_000_000), (10_000_000_000, 100_000_000_000), (100_000_000_000, float("inf"))]

# 取引所が決めた区切り
TIMINGS = {
    "open_am": "朝の寄り付き後（9:00すぎ）",
    "close_am": "前場の終わり（11:30）",
    "open_pm": "後場の寄り付き（12:30すぎ）",
    "close_pm": "後場の終わり（15:30）",
    "manual": "手動で取得",
}


def update_company_list() -> pd.DataFrame:
    """JPXから上場会社一覧をダウンロードして保存する（月1回くらいで十分）。"""
    page = requests.get(JPX_PAGE, timeout=60)
    page.raise_for_status()
    links = re.findall(r'href="([^"]+data_j\.xlsx?)"', page.text)
    if not links:
        raise RuntimeError("JPXのページで上場会社一覧のファイルが見つかりませんでした")
    url = requests.compat.urljoin(JPX_PAGE, links[0])
    content = requests.get(url, timeout=60).content
    df = pd.read_excel(io.BytesIO(content), dtype={"コード": str})

    # 株式だけ残す（ETFやREITは除く）
    df = df[df["市場・商品区分"].str.contains("内国株式", na=False)]
    df = df.rename(columns={
        "コード": "code",
        "銘柄名": "name",
        "市場・商品区分": "market",
        "33業種区分": "sector",
    })[["code", "name", "market", "sector"]]
    df["market"] = df["market"].str.replace("（内国株式）", "", regex=False)

    DATA_DIR.mkdir(exist_ok=True)
    df.to_csv(LIST_FILE, index=False, encoding="utf-8-sig")
    return df


def load_company_list() -> pd.DataFrame:
    if not LIST_FILE.exists():
        return update_company_list()
    return pd.read_csv(LIST_FILE, dtype={"code": str}, encoding="utf-8-sig")


def load_shares() -> dict[str, float]:
    """保存してある株の数（会社コード → 株数）。"""
    if not SHARES_FILE.exists():
        return {}
    df = pd.read_csv(SHARES_FILE, dtype={"code": str})
    return dict(zip(df["code"], df["shares"]))


def update_shares(limit: int | None = SHARES_PER_RUN, workers: int = 8) -> int:
    """株の数を集めて保存する。

    まだ持っていない会社を優先し、そのあと古い順に、最大 limit 社まで集め直す（limit=None なら全社）。
    株の数はめったに変わらないので、毎回少しずつ新しくすれば十分。集めた社数を返す。
    """
    from concurrent.futures import ThreadPoolExecutor

    codes = list(load_company_list()["code"])
    if SHARES_FILE.exists():
        old = pd.read_csv(SHARES_FILE, dtype={"code": str})
        old = old[old["code"].isin(codes)]
    else:
        old = pd.DataFrame(columns=["code", "shares", "updated"])
    have = set(old["code"])
    order = [c for c in codes if c not in have] + list(old.sort_values("updated")["code"])
    targets = order if limit is None else order[:limit]

    def get(code):
        try:
            v = yf.Ticker(f"{code}.T").fast_info["shares"]
            return code, float(v) if v else None
        except Exception:
            return code, None

    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        got = {c: v for c, v in pool.map(get, targets) if v}
    today = datetime.now(JST).strftime("%Y-%m-%d")
    new = pd.DataFrame({"code": list(got), "shares": list(got.values()), "updated": today})
    merged = pd.concat([old[~old["code"].isin(got)], new]).sort_values("code")
    DATA_DIR.mkdir(exist_ok=True)
    merged.to_csv(SHARES_FILE, index=False)
    return len(got)


def fetch_top_gainers(top_n: int | None = 10, min_trading_value: float = 0) -> pd.DataFrame:
    """全上場株の値上がり率を計算して、上位 top_n 社を返す（top_n=None なら全社）。

    min_trading_value: 売買代金（円）がこれ未満の会社は除く。
    時価総額（market_cap）は 株価×保存してある株の数。株の数がまだない会社は空になる。
    """
    companies = load_company_list()
    shares = load_shares()
    prices = _download_prices([f"{c}.T" for c in companies["code"]])

    rows = []
    for code in companies["code"]:
        p = prices.get(f"{code}.T")
        if p is None or len(p) < 2:
            continue
        prev_close = p["Close"].iloc[-2]
        last = p["Close"].iloc[-1]
        volume = p["Volume"].iloc[-1]
        if not prev_close:
            continue
        rows.append({
            "code": code,
            "price": last,
            "change": last - prev_close,
            "change_pct": (last / prev_close - 1) * 100,
            "trading_value": last * volume,
            "market_cap": last * shares[code] if code in shares else None,
            "date": p.index[-1].strftime("%Y-%m-%d"),
        })

    result = pd.DataFrame(rows).merge(companies, on="code")
    # 一番新しい取引日のものだけ（取引停止中の会社を除く）
    result = result[result["date"] == result["date"].max()]
    result = result[result["trading_value"] >= min_trading_value]
    result = result.sort_values("change_pct", ascending=False)
    if top_n is not None:
        result = result.head(top_n)
    return result.reset_index(drop=True)


def _download_prices(tickers: list[str], chunk: int = 300, retries: int = 4) -> dict[str, pd.DataFrame]:
    """一度にたくさん頼むと断られるので、小分けにして取得する。断られた分は少し待ってやり直す。"""
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    result: dict[str, pd.DataFrame] = {}
    pending = list(tickers)
    for attempt in range(retries):
        failed = []
        for i in range(0, len(pending), chunk):
            part = pending[i:i + chunk]
            data = yf.download(
                part, period="5d", interval="1d", group_by="ticker",
                auto_adjust=False, threads=True, progress=False,
            )
            for t in part:
                if t in data.columns.get_level_values(0):
                    p = data[t].dropna(subset=["Close"])
                    if len(p):
                        result[t] = p
                        continue
                failed.append(t)
            time.sleep(2)
        if not failed:
            break
        pending = failed
        time.sleep(10 * (attempt + 1))
    return result


def detail_targets(df: pd.DataFrame) -> pd.DataFrame:
    """詳しい情報を集める会社：絞り込み（売買代金・市場・時価総額）それぞれの上位 TOP_N 社を合わせたもの。

    すべての組み合わせの分を集めると時間がかかりすぎるので、1つずつ絞ったときの上位だけにする。
    """
    picked = [df[df["trading_value"] >= v].head(TOP_N) for v in TRADING_VALUE_STEPS]
    picked += [df[df["market"] == m].head(TOP_N) for m in MARKETS]
    picked += [df[(df["market_cap"] >= lo) & (df["market_cap"] < hi)].head(TOP_N) for lo, hi in MARKET_CAP_STEPS]
    return pd.concat(picked).drop_duplicates("code")


# 記録に書く列（会社名・業種・市場は会社の一覧から引けるので書かない）
ROW_COLUMNS = ["code", "price", "change", "change_pct", "trading_value", "market_cap"]


def save_snapshot(df: pd.DataFrame, timing: str, details: dict | None = None) -> Path:
    """取得した結果を、あとから見返せるように保存する。

    rows は値上がりした会社（値上がり率の高い順）。1社を [コード, 株価, 値上がり額, 値上がり率, 売買代金, 時価総額] の
    並びで書いて、記録を小さくする。会社名・業種・市場は会社の一覧（companies.csv）から引く。
    details は会社コードごとの指標とニュース（あれば）。
    """
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(JST)
    path = SNAPSHOT_DIR / f"{now:%Y-%m-%d_%H%M}_{timing}.json"
    rows = df[df["change_pct"] > 0].copy()
    if "market_cap" not in rows:
        rows["market_cap"] = None
    rows["change_pct"] = rows["change_pct"].round(2)
    rows["trading_value"] = rows["trading_value"].round(-4)
    rows["market_cap"] = rows["market_cap"].round(-6)
    rows = rows[ROW_COLUMNS].astype(object).where(rows[ROW_COLUMNS].notna(), None)
    payload = {
        "taken_at": now.isoformat(timespec="minutes"),
        "timing": timing,
        "columns": ROW_COLUMNS,
        "rows": rows.values.tolist(),
        "details": _compact_details(details or {}),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return path


def _compact_details(details: dict) -> dict:
    out = {}
    for code, d in details.items():
        m = d.get("metrics")
        if m:
            m = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in m.items()}
        news = [{"title": n["title"][:80], "link": n["link"], "source": n.get("source", ""),
                 "published": n.get("published")} for n in d.get("news", [])]
        out[code] = {"metrics": m, "news": news}
    return out


def prune_snapshots(keep_days: int = KEEP_DAYS) -> int:
    """古い記録（keep_days 日より前）を消す。消した数を返す。"""
    if not SNAPSHOT_DIR.exists():
        return 0
    limit = (datetime.now(JST).date().toordinal() - keep_days)
    removed = 0
    for f in SNAPSHOT_DIR.glob("*.json"):
        try:
            day = datetime.strptime(f.name[:10], "%Y-%m-%d").date().toordinal()
        except ValueError:
            continue
        if day < limit:
            f.unlink()
            removed += 1
    return removed


def list_snapshots() -> list[dict]:
    """保存済みの結果を新しい順に返す。rows は1社1つの辞書（会社名・業種・市場つき）にそろえて返す。"""
    if not SNAPSHOT_DIR.exists():
        return []
    master = load_company_list().set_index("code")[["name", "sector", "market"]].to_dict("index")
    items = []
    for f in sorted(SNAPSHOT_DIR.glob("*.json"), reverse=True):
        data = json.loads(f.read_text(encoding="utf-8-sig"))
        data["file"] = f.name
        if "columns" in data:   # 小さく書いた新しい記録
            rows = []
            for values in data["rows"]:
                r = dict(zip(data["columns"], values))
                r.update(master.get(r["code"], {"name": r["code"], "sector": "不明", "market": "不明"}))
                rows.append(r)
            data["rows"] = rows
        items.append(data)
    return items


if __name__ == "__main__":
    import sys

    timing = sys.argv[1] if len(sys.argv) > 1 else "manual"
    top = fetch_top_gainers()
    print(top[["code", "name", "sector", "price", "change_pct"]].to_string())
    print("保存先:", save_snapshot(top, timing))
