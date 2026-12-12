"""大盤融資資料 → margin.json（給 iPhone「資產」App 的市場分頁畫趨勢圖）

台股：上市融資金額（FinMind TaiwanStockTotalMarginPurchaseShortSale，備援證交所 MI_MARGN）
      ＋上櫃融資金額（櫃買中心 margin/balance 合計列「融資金(仟元)」）。單位：元。
美股：FINRA 每月 Debit Balances in Customers' Securities Margin Accounts。單位：百萬美元。

抓不到就保留舊資料、不填 0（失敗時 exit 1 讓 Actions 顯示紅燈）。
用法：python fetch_margin.py            # 每日增量（最近 15 天＋FINRA 全表）
      python fetch_margin.py --backfill 2024-01-01   # 一次回補
"""
import io, json, sys, time, datetime as dt, pathlib
import requests

OUT = pathlib.Path(__file__).with_name("margin.json")
UA = {"User-Agent": "Mozilla/5.0 (Macintosh) market-data-bot"}
TW = dt.timezone(dt.timedelta(hours=8))


def load():
    if OUT.exists():
        return json.loads(OUT.read_text())
    return {"tw": [], "us": []}


def twse_finmind(start, end=None):
    p = {"dataset": "TaiwanStockTotalMarginPurchaseShortSale", "start_date": start}
    if end: p["end_date"] = end
    r = requests.get("https://api.finmindtrade.com/api/v4/data", params=p, headers=UA, timeout=60)
    r.raise_for_status()
    return {x["date"]: float(x["TodayBalance"]) for x in r.json()["data"] if x["name"] == "MarginPurchaseMoney"}


def twse_official(day):
    r = requests.get("https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN",
                     params={"date": day.strftime("%Y%m%d"), "selectType": "MS", "response": "json"}, headers=UA, timeout=30)
    d = r.json()
    if d.get("stat") != "OK":
        return None
    for row in d["tables"][0]["data"]:
        if row[0].startswith("融資金額"):
            return float(row[5].replace(",", "")) * 1000
    return None


def tpex(day):
    r = requests.get("https://www.tpex.org.tw/www/zh-tw/margin/balance",
                     params={"date": day.strftime("%Y/%m/%d"), "response": "json"}, headers=UA, timeout=30)
    d = r.json()
    for t in d.get("tables", []):
        for row in t.get("summary") or []:
            if "融資金" in row[1]:
                v = row[6].replace(",", "")
                return float(v) * 1000 if v else None
    return None


def finra():
    import openpyxl
    r = requests.get("https://www.finra.org/sites/default/files/2021-03/margin-statistics.xlsx", headers=UA, timeout=60)
    r.raise_for_status()
    ws = openpyxl.load_workbook(io.BytesIO(r.content), read_only=True).worksheets[0]
    out = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        if row and row[0] and row[1]:
            out.append({"m": str(row[0])[:7], "debit": float(row[1])})
    if len(out) < 100:
        raise RuntimeError(f"FINRA 資料筆數異常：{len(out)}")
    return sorted(out, key=lambda x: x["m"])


def wilshire_monthly():
    """Wilshire 5000 全市值指數月收盤（Yahoo ^W5000）。官方說法：1 點約等於 10 億美元市值，所以點數≈美股總市值（十億美元）。"""
    r = requests.get("https://query1.finance.yahoo.com/v8/finance/chart/%5EW5000",
                     params={"period1": 852076800, "period2": int(time.time()) + 86400, "interval": "1mo"}, headers=UA, timeout=60)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    out = {}
    for t, c in zip(res["timestamp"], res["indicators"]["quote"][0]["close"]):
        if c:
            out[dt.datetime.utcfromtimestamp(t + 86400 * 3).strftime("%Y-%m")] = round(c, 1)  # 月線標在月初，收盤＝月底
    if len(out) < 100:
        raise RuntimeError(f"W5000 筆數異常：{len(out)}")
    return out


def main():
    data = load()
    tw = {x["d"]: x for x in data["tw"]}
    errors = []
    today = dt.datetime.now(TW).date()
    backfill = sys.argv[sys.argv.index("--backfill") + 1] if "--backfill" in sys.argv else None
    start = dt.date.fromisoformat(backfill) if backfill else today - dt.timedelta(days=15)

    # 上市：FinMind 一次抓整段，失敗改證交所逐日
    try:
        twse = twse_finmind(start.isoformat())
    except Exception as e:
        errors.append(f"FinMind：{e}")
        twse = {}
        d = start
        while d <= today:
            if d.weekday() < 5:
                try:
                    v = twse_official(d)
                    if v: twse[d.isoformat()] = v
                except Exception as e2:
                    errors.append(f"TWSE {d}：{e2}")
                time.sleep(1.5)
            d += dt.timedelta(days=1)

    # 上櫃：逐日（只抓上市有資料的交易日，已有就跳過）
    for ds in sorted(twse):
        row = tw.get(ds, {"d": ds})
        row["twse"] = twse[ds]
        if not row.get("otc"):
            try:
                v = tpex(dt.date.fromisoformat(ds))
                if v: row["otc"] = v
                else: errors.append(f"TPEx {ds} 無合計列")
            except Exception as e:
                errors.append(f"TPEx {ds}：{e}")
            time.sleep(0.6 if backfill else 0.3)
        tw[ds] = row
    data["tw"] = sorted(tw.values(), key=lambda x: x["d"])

    old_mcap = {x["m"]: x.get("mcap") for x in data.get("us", [])}
    try:
        data["us"] = finra()
    except Exception as e:
        errors.append(f"FINRA：{e}")
    # 美股總市值（十億美元）→ App 算融資負債比＝debit（百萬）÷(mcap×1000)
    try:
        w = wilshire_monthly()
    except Exception as e:
        errors.append(f"W5000：{e}"); w = {}
    for x in data["us"]:
        v = w.get(x["m"]) or old_mcap.get(x["m"])
        if v: x["mcap"] = v

    data["updated"] = dt.datetime.now(TW).strftime("%Y-%m-%d %H:%M")
    data["units"] = {"tw": "TWD", "us": "debit=USD million, mcap=Wilshire 5000 points≈USD billion"}
    OUT.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    last = data["tw"][-1] if data["tw"] else {}
    print(f"tw {len(data['tw'])} 筆，最新 {last}；us {len(data['us'])} 筆，最新 {data['us'][-1] if data['us'] else None}")
    if errors:
        print("⚠️ " + "\n⚠️ ".join(errors[:30]))
        # 增量模式有錯才算失敗（回補時個別日缺資料可接受）
        if not backfill:
            sys.exit(1)


if __name__ == "__main__":
    main()
