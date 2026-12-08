"""验证 6 个快照风格因子 (舆情/预期/资金/事件/筹码/红利) 端到端生效。

独立于后端进程, 直接构造 engine 跑 _build_cross_section, 输出各快照因子的
得分非零覆盖率 + 前几名样本, 用于确认四块新因子 (预期/资金/事件/筹码) 落地。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.tickflow.repository import DataStore, KlineRepository  # noqa: E402
from app.backtest.engine import BacktestEngine  # noqa: E402
from app.api.factor_rank import _build_cross_section, ALL_STYLES  # noqa: E402


def main() -> None:
    store = DataStore(ROOT / "data")
    engine = BacktestEngine(KlineRepository(store))

    print("构建截面 (加载因子面板 + 6 个快照因子)...")
    cross, data_date = _build_cross_section(engine)
    print(f"截面: {cross.height} 只, data_date={data_date}")

    print("\n=== 各风格得分非零覆盖率 ===")
    for s in ALL_STYLES:
        col = f"_score_{s}"
        if col not in cross.columns:
            print(f"  {s}: 缺列")
            continue
        nz = cross.filter(cross[col].is_not_null() & (cross[col] != 0)).height
        print(f"  {s}: {nz}/{cross.height} 非零 ({nz / cross.height:.1%})")

    print("\n=== 综合得分 Top10 ===")
    top = cross.sort("composite_score", descending=True, nulls_last=True).head(10)
    cols = ["symbol", "name", "composite_score"] + [f"_score_{s}" for s in ALL_STYLES]
    for row in top.select(cols).to_dicts():
        snap = {s: round(row[f"_score_{s}"] or 0, 3) for s in ["舆情", "预期", "资金", "事件", "筹码", "红利"]}
        print(f"  {row['name']} {row['symbol']} 综合={round(row['composite_score'] or 0, 3)} 快照={snap}")


if __name__ == "__main__":
    main()
