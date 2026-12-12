"""从 aurumq-rl 参考实现提取 GTJA191 的 191 个公式文本 + 元数据。

仅作一次性提取参考 (formula-only), 不 vendor 第三方代码。
输出: /tmp/gtja191_ref/formulas.json
"""
from __future__ import annotations

import glob
import json
import re

SRC_DIR = r"C:\Users\admin\AppData\Local\Temp\gtja191_ref"


def main() -> None:
    files = sorted(glob.glob(f"{SRC_DIR}/batch_*.py"))
    out = []
    for f in files:
        src = open(f, encoding="utf-8").read()
        # 每个 def gtja_NNN 到下一个 def 之间
        for m in re.finditer(r"def (gtja_\d+)\(panel.*?(?=\ndef |\Z)", src, re.S):
            b = m.group(0)
            fid = int(m.group(1).split("_")[1])
            fm = re.search(
                r"Guotai Junan Formula\n\s*-+\n\s*(.*?)\n\s*(?:Reference|Required panel columns)",
                b, re.S,
            )
            formula = fm.group(1).strip() if fm else ""
            dm = re.search(r"Direction: ``([^`]+)``", b)
            cm = re.search(r"Category: ``([^`]+)``", b)
            out.append({
                "id": fid,
                "formula": formula,
                "direction": dm.group(1) if dm else "",
                "category": cm.group(1) if cm else "",
            })
    out.sort(key=lambda x: x["id"])
    json.dump(out, open(f"{SRC_DIR}/formulas.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("提取因子数:", len(out))
    from collections import Counter
    print("direction:", dict(Counter(o["direction"] for o in out)))
    print("category:", dict(Counter(o["category"] for o in out)))


if __name__ == "__main__":
    main()
