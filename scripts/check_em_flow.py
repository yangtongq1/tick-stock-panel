import json
import sys
import urllib.request

dd = sys.argv[1]
url = (
    "https://datacenter-web.eastmoney.com/api/data/v1/get"
    "?reportName=RPT_INDUSTRY_FUNDFLOW&columns=ALL&pageSize=5&pageNumber=1"
    "&sortColumns=NET_INFLOW&sortTypes=-1"
    f"&filter=%28TRADE_DATE%3D%272026-11-{dd}%27%29"
)
req = urllib.request.Request(url, headers={
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://data.eastmoney.com/",
})
d = json.loads(urllib.request.urlopen(req, timeout=12).read().decode())
rows = ((d.get("result") or {}).get("data")) or []
print(f"== 2026-11-{dd}: {len(rows)} rows")
for r in rows[:3]:
    print(" ", r.get("BOARD_NAME"), "chg:", r.get("CHANGE_RATE"),
          "net(亿):", round((r.get("NET_INFLOW") or 0) / 1e8, 1),
          "ratio:", round(r.get("NET_INFLOW_RATIO") or 0, 3))
