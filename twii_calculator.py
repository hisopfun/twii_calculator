"""
台灣加權指數計算器

原理：
  TWSE 發行量加權股價指數公式（連鎖加權法）：
      指數 = (當期市值 / 基期市值) × 100
      基期：民國 55 年 (1966) 年底，基值 = 100

  由於基期市值為歷史固定值，此程式以「還原法」估算：
      基期市值 ≈ 當期總市值 / (官方指數 / 100)

  注意：官方指數有除權息與成份調整，此計算為近似值。
"""

import sys
import json
import argparse
import requests
from datetime import date
from pathlib import Path
from typing import Dict, Optional, Tuple


# TWSE OpenAPI 端點（最新交易日）
STOCK_DAY_ALL_URL      = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
COMPANY_INFO_URL       = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"
MI_INDEX_URL           = "https://openapi.twse.com.tw/v1/exchangeReport/MI_INDEX"

# TWSE 歷史查詢端點
# 注意：STOCK_DAY_ALL_HIST 的 date 參數無法精確篩選日期，永遠回傳最近一個交易日資料
STOCK_DAY_ALL_HIST_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY_ALL"
MI_5MINS_HIST_URL      = "https://www.twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST"

# 基期常數（民國 55 年底，依官方設定）
BASE_VALUE = 100.0

# 本機快取：儲存由官方指數還原的基期市值，供無官方指數時估算用
BASE_CACHE_FILE = Path(__file__).parent / ".base_market_cap_cache.json"


def load_base_market_cap() -> Optional[dict]:
    """讀取快取的基期市值。回傳 dict 含 base_market_cap / derived_from_date / derived_from_index，或 None。"""
    try:
        return json.loads(BASE_CACHE_FILE.read_text())
    except Exception:
        return None


def save_base_market_cap(base_market_cap: float, derived_date: str, derived_index: float) -> None:
    """將基期市值寫入快取檔。"""
    BASE_CACHE_FILE.write_text(json.dumps({
        "base_market_cap":    base_market_cap,
        "derived_from_date":  derived_date,
        "derived_from_index": derived_index,
    }, indent=2))


def parse_query_date(date_str: str) -> str:
    """將 YYYY/MM/DD 或 YYYYMMDD 統一轉為 YYYYMMDD。"""
    clean = date_str.replace("/", "").replace("-", "")
    if len(clean) != 8 or not clean.isdigit():
        raise ValueError(f"日期格式錯誤：{date_str}，請使用 YYYY/MM/DD 或 YYYYMMDD")
    return clean


def ce_to_roc(ce_date: str) -> str:
    """將 YYYYMMDD 轉為 7 位民國日期字串（如 1150607）。"""
    roc_year = int(ce_date[:4]) - 1911
    return f"{roc_year:03d}{ce_date[4:6]}{ce_date[6:]}"


def fetch_stock_prices(query_date: Optional[str] = None) -> Tuple[Dict[str, dict], str]:
    """
    從 TWSE 取得所有上市股票收盤價。
    query_date 為 YYYYMMDD，None 表示最新交易日。
    回傳 (prices, actual_date)，actual_date 為實際資料日期（YYYYMMDD）。
    注意：歷史端點無法精確篩選指定日期，永遠回傳最近一個交易日。
    """
    if query_date is None:
        resp = requests.get(STOCK_DAY_ALL_URL, timeout=30)
        resp.raise_for_status()
        prices: Dict[str, dict] = {}
        for row in resp.json():
            code      = row.get("Code", "").strip()
            close_str = row.get("ClosingPrice", "").replace(",", "").strip()
            if not code or close_str in ("", "--", "除權息", "除息", "除權"):
                continue
            try:
                prices[code] = {"name": row.get("Name", "").strip(), "close": float(close_str)}
            except ValueError:
                continue
        return prices, ""

    resp = requests.get(
        STOCK_DAY_ALL_HIST_URL,
        params={"date": query_date, "response": "json"},
        timeout=30,
    )
    resp.raise_for_status()
    body = resp.json()
    if body.get("stat") != "OK":
        raise ValueError(f"TWSE 回傳 stat={body.get('stat')!r}，日期 {query_date} 可能為非交易日")

    actual_date: str = body.get("date", "")  # 實際資料日期，TWSE 回傳格式為 YYYYMMDD
    fields    = body.get("fields", [])
    code_idx  = fields.index("證券代號")
    name_idx  = fields.index("證券名稱")
    close_idx = fields.index("收盤價")

    prices = {}
    for row in body.get("data", []):
        code      = row[code_idx].strip()
        close_str = row[close_idx].replace(",", "").strip()
        if not code or close_str in ("", "--", "除權息", "除息", "除權"):
            continue
        try:
            prices[code] = {"name": row[name_idx].strip(), "close": float(close_str)}
        except ValueError:
            continue
    return prices, actual_date


def fetch_issued_shares() -> Dict[str, float]:
    """從 TWSE 取得所有上市公司已發行股數（普通股）。"""
    resp = requests.get(COMPANY_INFO_URL, timeout=30)
    resp.raise_for_status()

    shares: Dict[str, float] = {}
    for row in resp.json():
        code       = row.get("公司代號", "").strip()
        shares_str = row.get("已發行普通股數或TDR原股發行股數", "").replace(",", "").strip()
        if not code or not shares_str:
            continue
        try:
            shares[code] = float(shares_str)
        except ValueError:
            continue
    return shares


def fetch_official_index(query_date: Optional[str] = None) -> Tuple[Optional[float], str]:
    """
    從 TWSE 取得官方「發行量加權股價指數」收盤值。
    query_date 為 YYYYMMDD，None 表示最新交易日。
    回傳 (指數值, 7位民國日期字串)；若取得失敗則回傳 (None, "")。
    """
    if query_date is None:
        try:
            resp = requests.get(MI_INDEX_URL, timeout=30)
            resp.raise_for_status()
            for row in resp.json():
                if row.get("指數") == "發行量加權股價指數":
                    return float(row["收盤指數"].replace(",", "")), row.get("日期", "")
        except Exception:
            pass
        return None, ""

    # 歷史查詢：MI_5MINS_HIST 回傳整個月的每日收盤指數，再依日期篩選
    try:
        resp = requests.get(
            MI_5MINS_HIST_URL,
            params={"date": query_date, "response": "json"},
            timeout=30,
        )
        resp.raise_for_status()
        body = resp.json()
        if body.get("stat") != "OK":
            return None, ""

        # 資料列的日期格式為民國 "YYY/MM/DD"（如 "115/06/05"）
        roc_year    = int(query_date[:4]) - 1911
        target_date = f"{roc_year}/{query_date[4:6]}/{query_date[6:]}"
        fields      = body.get("fields", [])
        close_idx   = next((i for i, f in enumerate(fields) if "收盤" in f), 4)

        for row in body.get("data", []):
            if row[0].strip() == target_date:
                close_val = row[close_idx].replace(",", "").strip()
                return float(close_val), ce_to_roc(query_date)
    except Exception:
        pass
    return None, ""


def calc_weighted_index(
    prices: Dict[str, dict],
    shares: Dict[str, float],
    official_index: Optional[float],
    cached_base: Optional[dict] = None,
) -> dict:
    """
    計算市值加權指數。

    步驟：
      1. 合併收盤價與股數，計算各股市值。
      2. 加總得到全市場總市值。
      3. 優先用官方指數還原基期市值；若無，則使用快取的基期市值估算。
      4. 依市值排序，標記前 20 大成份股。
    """
    records = []
    total_market_cap = 0.0

    matched_codes = set(prices) & set(shares)
    for code in matched_codes:
        p = prices[code]
        s = shares[code]
        market_cap = p["close"] * s
        records.append({
            "code":       code,
            "name":       p["name"],
            "close":      p["close"],
            "shares":     s,
            "market_cap": market_cap,
        })
        total_market_cap += market_cap

    if total_market_cap == 0:
        return {"total_market_cap": 0, "stocks": [], "top_holdings": [], "index_proxy": None,
                "computed_base_market_cap": None, "index_source": None}

    for r in records:
        r["weight_pct"] = r["market_cap"] / total_market_cap * 100

    records.sort(key=lambda x: x["market_cap"], reverse=True)

    index_proxy          = None
    computed_base        = None
    index_source         = None

    if official_index:
        # 官方指數已知 → 還原基期市值（同時儲存供後續快取）
        computed_base = total_market_cap / (official_index / BASE_VALUE)
        index_proxy   = (total_market_cap / computed_base) * BASE_VALUE
        index_source  = "official"
    elif cached_base:
        # 無官方指數 → 以快取基期市值估算
        index_proxy  = (total_market_cap / cached_base["base_market_cap"]) * BASE_VALUE
        index_source = f"cached ({cached_base['derived_from_date']})"

    return {
        "total_market_cap":      total_market_cap,
        "stock_count":           len(records),
        "matched_count":         len(matched_codes),
        "price_only_count":      len(prices) - len(matched_codes),
        "stocks":                records,
        "top_holdings":          records[:20],
        "index_proxy":           index_proxy,
        "computed_base_market_cap": computed_base,
        "index_source":          index_source,
    }


def roc_to_ce(roc_date: str) -> str:
    """將民國日期字串（如 1150605）轉為西元格式（2026/06/05）。"""
    if len(roc_date) != 7:
        return roc_date
    year = int(roc_date[:3]) + 1911
    return f"{year}/{roc_date[3:5]}/{roc_date[5:]}"


def print_report(
    data: dict,
    official_index: Optional[float],
    twse_date: str,
    actual_price_date: str = "",
) -> None:
    total_cap = data["total_market_cap"]
    count     = data["stock_count"]

    if twse_date:
        ce_date = roc_to_ce(twse_date)
    elif actual_price_date:
        ce_date = f"{actual_price_date[:4]}/{actual_price_date[4:6]}/{actual_price_date[6:]}"
    else:
        ce_date = date.today().strftime("%Y/%m/%d")

    print("=" * 65)
    print(f"  台灣加權指數計算報告  資料日期：{ce_date}")
    print("=" * 65)
    print(f"  合併計算股票數：  {count:,} 檔")
    print(f"  全市場總市值：    {total_cap / 1e12:,.3f} 兆元")

    index_proxy  = data["index_proxy"]
    index_source = data.get("index_source")

    if official_index and index_proxy is not None:
        diff_pct = (index_proxy - official_index) / official_index * 100
        print(f"\n  ┌─ 指數比對 ─────────────────────────────────────┐")
        print(f"  │  官方加權指數（TWSE）  : {official_index:>12,.2f} 點         │")
        print(f"  │  本程式估算指數        : {index_proxy:>12,.2f} 點         │")
        print(f"  │  差異                  : {diff_pct:>+11.3f}%         │")
        print(f"  └──────────────────────────────────────────────────┘")
        print(f"  ※ 差異來源：ETF/特殊股排除差異、除權息調整累積效果")
    elif index_proxy is not None:
        # 將快取來源的民國日期轉為西元供顯示
        src_display = index_source or ""
        if src_display.startswith("cached (") and src_display.endswith(")"):
            roc_part = src_display[8:-1]
            src_display = f"cached ({roc_to_ce(roc_part)})"
        print(f"\n  ┌─ 指數估算（快取基期）──────────────────────────┐")
        print(f"  │  本程式估算指數        : {index_proxy:>12,.2f} 點         │")
        print(f"  │  基期來源              : {src_display:<26}│")
        print(f"  └──────────────────────────────────────────────────┘")
        print(f"  ※ 官方指數不可用，以快取基期市值估算，僅供參考")

    print()
    print("── 市值前 20 大成份股 ─────────────────────────────────────")
    print(f"{'#':>3} {'代號':<7} {'名稱':<12} {'收盤價':>9} {'市值(億)':>11} {'權重(%)':>8}")
    print("-" * 65)
    for i, s in enumerate(data["top_holdings"], 1):
        print(
            f"{i:>3} {s['code']:<7} {s['name']:<12} "
            f"{s['close']:>9,.2f} "
            f"{s['market_cap']/1e8:>11,.1f} "
            f"{s['weight_pct']:>7.3f}%"
        )

    top20_weight = sum(s["weight_pct"] for s in data["top_holdings"])
    print("-" * 65)
    print(f"{'前 20 大合計':>35}   {top20_weight:>7.3f}%")
    print("=" * 65)


def main() -> None:
    parser = argparse.ArgumentParser(description="台灣加權指數計算器")
    parser.add_argument(
        "--date", "-d",
        metavar="YYYYMMDD",
        help="指定查詢日期（格式：YYYYMMDD 或 YYYY/MM/DD），預設為最新交易日",
    )
    args = parser.parse_args()

    query_date: Optional[str] = None
    if args.date:
        try:
            query_date = parse_query_date(args.date)
        except ValueError as e:
            print(f"[錯誤] {e}", file=sys.stderr)
            sys.exit(1)

    print("正在從 TWSE 抓取上市股票收盤價…")
    try:
        prices, actual_price_date = fetch_stock_prices(query_date)
    except (requests.RequestException, ValueError) as e:
        print(f"[錯誤] 無法取得收盤價：{e}", file=sys.stderr)
        sys.exit(1)

    print(f"  → 取得 {len(prices):,} 檔股票收盤價")
    if query_date and actual_price_date and actual_price_date != query_date:
        ce_actual = f"{actual_price_date[:4]}/{actual_price_date[4:6]}/{actual_price_date[6:]}"
        print(f"  ⚠ 注意：TWSE 收盤價資料實際日期為 {ce_actual}（不支援指定歷史日期，永遠回傳最近交易日）")

    print("正在從 TWSE 抓取發行股數…")
    try:
        shares = fetch_issued_shares()
    except requests.RequestException as e:
        print(f"[錯誤] 無法取得發行股數：{e}", file=sys.stderr)
        sys.exit(1)

    print(f"  → 取得 {len(shares):,} 家公司發行股數")

    print("正在從 TWSE 取得官方加權指數…")
    official_index, twse_date = fetch_official_index(query_date)
    if official_index:
        print(f"  → 官方指數：{official_index:,.2f} 點（{roc_to_ce(twse_date)}）")
    else:
        print("  → 無法取得官方指數（非交易日或 API 異常）")

    cached_base = load_base_market_cap()
    if not official_index and cached_base:
        print(f"  → 使用快取基期市值（來源：{cached_base['derived_from_date']}，指數 {cached_base['derived_from_index']:,.2f}）")

    print("正在計算加權指數…")
    data = calc_weighted_index(prices, shares, official_index, cached_base)

    # 當官方指數成功取得時，更新快取
    if official_index and data.get("computed_base_market_cap"):
        save_base_market_cap(
            data["computed_base_market_cap"],
            twse_date,
            official_index,
        )

    print()
    print_report(data, official_index, twse_date, actual_price_date)


if __name__ == "__main__":
    main()
