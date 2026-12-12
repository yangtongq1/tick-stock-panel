"""从 aurumq-rl 参考实现的 _ENTRIES 列表提取 GTJA191 完整元数据。

输出: C:\\Users\\admin\\AppData\\Local\\Temp\\gtja191_ref\\entries.json
含 id/direction/category/description/quality_flag。
"""
from __future__ import annotations

import ast
import glob
import json

SRC_DIR = r"C:\Users\admin\AppData\Local\Temp\gtja191_ref"


def main() -> None:
    entries = []
    for f in sorted(glob.glob(f"{SRC_DIR}/batch_*.py")):
        src = open(f, encoding="utf-8").read()
        tree = ast.parse(src)
        # 直接遍历所有 FactorEntry(...) 调用 (无论 _ENTRIES 列表还是 register_gtja191 包裹)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "FactorEntry":
                kw = {k.arg: k.value for k in node.keywords if k.arg}
                entries.append({
                    "id": ast.literal_eval(kw["id"]),
                    "direction": ast.literal_eval(kw["direction"]),
                    "category": ast.literal_eval(kw["category"]),
                    "description": ast.literal_eval(kw["description"]),
                    "quality_flag": ast.literal_eval(kw.get("quality_flag", ast.Constant(0))),
                })
    entries.sort(key=lambda e: int(e["id"].split("_")[1]))
    json.dump(entries, open(f"{SRC_DIR}/entries.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    from collections import Counter
    print("提取因子数:", len(entries))
    print("direction:", dict(Counter(e["direction"] for e in entries)))
    print("category:", dict(Counter(e["category"] for e in entries)))
    print("quality_flag:", dict(Counter(e["quality_flag"] for e in entries)))


if __name__ == "__main__":
    main()
