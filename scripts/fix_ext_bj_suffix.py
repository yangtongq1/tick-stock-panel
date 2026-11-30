"""修复扩展概念/行业表的 BJ 后缀脏行。

背景: normalize_symbol 兜底规则曾是 "6开头→SH, 其余→SZ", 920xxx 北交所股
在 instruments 维表未命中时被写成 .SZ; snapshot 表 merge 语义按 symbol
判重, .BJ/.SZ 两行并存 → 同股概念拆散、板块统计虚增。

修复: 对 92/43/83/87 开头但非 .BJ 后缀的行:
  1. 若同 code 的 .BJ 行存在 → 概念/行业列取两者并集 (去重保序), 丢弃 .SZ 行
  2. 否则 → 后缀直接改为 .BJ
同时把行业表 200xxx/900xxx B 股标 .SZ 保留不动 (B 股本来就是 SZ/SH 后缀)。

用法: python fix_ext_bj_suffix.py [data_dir]
"""
from __future__ import annotations

import sys
from pathlib import Path

import pyarrow.parquet as pq

BJ_PREFIX = ("92", "43", "83", "87")


def fix_table(parquet_path: Path, label_col: str) -> int:
    t = pq.ParquetFile(parquet_path).read()
    syms = [str(s) for s in t.column("symbol").to_pylist()]
    codes = [str(s).split(".")[0] for s in syms]

    # 找脏行: BJ 代码段但后缀非 .BJ
    dirty = {i for i, s in enumerate(syms)
             if codes[i].startswith(BJ_PREFIX) and not s.endswith(".BJ")}
    if not dirty:
        print(f"{parquet_path.parent.name}: 无脏行 ({t.num_rows} rows)")
        return 0

    # .BJ 行索引: code -> row index
    good: dict[str, int] = {}
    for i, s in enumerate(syms):
        if s.endswith(".BJ"):
            good.setdefault(codes[i], i)

    import pyarrow as pa
    # 概念/行业列: 并集合并 (分隔符 ; 去重保序)
    labels = t.column(label_col).to_pylist()
    n_merged = n_renamed = 0
    drop: set[int] = set()
    for i in dirty:
        code = codes[i]
        if code in good:
            g = good[code]
            if labels[i] and labels[g]:
                seen = set()
                merged = []
                for part in (labels[g] + ";" + labels[i]).split(";"):
                    p = part.strip()
                    if p and p not in seen:
                        seen.add(p)
                        merged.append(p)
                labels[g] = ";".join(merged)
            elif labels[i]:
                labels[g] = labels[i]
            drop.add(i)
            n_merged += 1
        else:
            # 无 .BJ 行 → 原地改后缀
            syms[i] = f"{code}.BJ"
            n_renamed += 1

    keep = [i for i in range(t.num_rows) if i not in drop]
    new_labels = pa.array([labels[i] for i in keep], type=t.column(label_col).type)
    new_syms = pa.array([syms[i] for i in keep], type=t.column("symbol").type)
    cols = []
    for cn in t.column_names:
        if cn == "symbol":
            cols.append(new_syms)
        elif cn == label_col:
            cols.append(new_labels)
        else:
            cols.append(t.column(cn).take(keep))
    out = pa.Table.from_arrays(cols, schema=t.schema)
    # 原子写: 先 .part 再替换
    tmp = parquet_path.with_suffix(".parquet.part")
    pq.write_table(out, tmp)
    tmp.replace(parquet_path)
    print(f"{parquet_path.parent.name}: 修复完成 — 合并 {n_merged} 行, 改后缀 {n_renamed} 行, "
          f"剩 {out.num_rows} 行 (原 {t.num_rows})")
    return n_merged + n_renamed


def main() -> None:
    data_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data")
    base = data_dir / "ext_data"
    total = 0
    for tid, label in [("ext_gn_ths", "所属概念"), ("ext_hy_ths", "所属同花顺行业")]:
        p = base / tid / "part.parquet"
        if p.exists():
            total += fix_table(p, label)
    print(f"合计修复 {total} 行" if total else "全部干净, 无需修复")


if __name__ == "__main__":
    main()
