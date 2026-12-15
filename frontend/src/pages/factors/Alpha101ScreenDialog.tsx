import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Filter, X } from 'lucide-react'
import { Modal } from '@/components/Modal'
import { api } from '@/lib/api'

/**
 * α101 因子筛股弹窗 — 全因子模块复用的「适配个股」能力。
 *
 * 与 /alpha101/rank 的 direction 语义一致: 1 = 看多因子值大侧 / -1 = 反向看多因子值小侧。
 * 只算单因子最新截面 (毫秒~秒级), 返回每只个股的因子原始值、方向对齐后的截面百分位
 * rank(0,1] (1=最适配) 与 z-score。
 */
export function Alpha101ScreenDialog({
  factorId,
  label,
  description,
  formula,
  defaultDirection = 1,
  onClose,
}: {
  factorId: number
  label: string
  description?: string
  formula?: string
  defaultDirection?: 1 | -1
  onClose: () => void
}) {
  const [direction, setDirection] = useState<1 | -1>(defaultDirection)
  const [topK, setTopK] = useState(50)
  const [board, setBoard] = useState('')

  const screen = useQuery({
    queryKey: ['alpha101-screen', factorId, direction, topK, board],
    queryFn: () => api.factorRankAlpha101Screen(factorId, direction, topK, 300, undefined, board || undefined),
    staleTime: 60_000,
  })

  const data = screen.data
  const rows = data?.rows ?? []

  const fmt = (v: number | null | undefined) => {
    if (v === null || v === undefined || !Number.isFinite(v)) return '—'
    const a = Math.abs(v)
    if (a !== 0 && (a >= 1e6 || a < 1e-4)) return v.toExponential(3)
    return v.toLocaleString('zh-CN', { maximumFractionDigits: 4 })
  }
  const fmtPct = (v: number | null | undefined) =>
    v === null || v === undefined || !Number.isFinite(v) ? '—' : `${(v * 100).toFixed(1)}%`

  return (
    <Modal
      onClose={onClose}
      labelledBy="alpha101-screen-title"
      panelClassName="flex max-h-[86vh] w-[92vw] max-w-xl flex-col overflow-hidden border border-border bg-surface shadow-xl rounded-card"
    >
      <div className="flex items-start justify-between gap-3 border-b border-border px-4 py-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <Filter className="h-4 w-4 shrink-0 text-accent" />
            <span id="alpha101-screen-title" className="truncate text-sm font-semibold text-foreground">
              {label} · 适配个股
            </span>
          </div>
          <div className="mt-1 line-clamp-2 text-[11px] text-muted">{description || formula}</div>
        </div>
        <button
          type="button"
          onClick={onClose}
          className="inline-flex h-8 w-8 shrink-0 items-center justify-center text-muted transition-colors hover:text-foreground"
          aria-label="关闭"
        >
          <X className="h-4 w-4" />
        </button>
      </div>

      <div className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-2">
        <span className="text-[11px] text-muted">方向</span>
        <div className="flex items-center gap-1">
          {([1, -1] as const).map(d => (
            <button
              key={d}
              type="button"
              onClick={() => setDirection(d)}
              className={`rounded-btn border px-2 py-1 text-[10px] transition-colors ${
                direction === d
                  ? 'border-accent/60 bg-accent/10 font-medium text-accent'
                  : 'border-border text-secondary hover:border-accent/40 hover:text-accent'
              }`}
            >
              {d === 1 ? '看多·因子值大侧' : '反向·因子值小侧'}
            </button>
          ))}
        </div>
        <span className="ml-2 text-[11px] text-muted">数量</span>
        <select
          value={topK}
          onChange={event => setTopK(Number(event.target.value))}
          className="rounded-input border border-border bg-surface px-2 py-1 text-xs text-foreground focus:border-accent focus:outline-none"
          aria-label="返回数量"
        >
          {[20, 50, 100, 200].map(n => <option key={n} value={n}>{n}</option>)}
        </select>
        <span className="ml-2 text-[11px] text-muted">板块</span>
        <select
          value={board}
          onChange={event => setBoard(event.target.value)}
          className="rounded-input border border-border bg-surface px-2 py-1 text-xs text-foreground focus:border-accent focus:outline-none"
          aria-label="板块"
        >
          <option value="">全部</option>
          <option value="cyb">创业板</option>
          <option value="kcb">科创板</option>
          <option value="sha">沪A</option>
          <option value="sza">深A</option>
        </select>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto">
        {screen.isLoading && (
          <div className="flex items-center justify-center gap-2 px-4 py-10 text-xs text-muted">
            <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-accent/30 border-t-accent" />
            正在计算该因子最新截面…
          </div>
        )}
        {screen.isError && (
          <div className="px-4 py-10 text-center text-xs text-danger">
            筛股失败 · {(screen.error as Error).message}
          </div>
        )}
        {!screen.isLoading && !screen.isError && rows.length === 0 && (
          <div className="px-4 py-10 text-center text-xs text-muted">
            {data?.note || '该因子暂无可用计算值（行业中性化因子缺行业归属时会跳过）。'}
          </div>
        )}
        {!screen.isLoading && !screen.isError && rows.length > 0 && (
          <div className="px-2 py-2">
            <div className="mb-1 flex items-center justify-between px-2 text-[10px] text-muted">
              <span>按方向适配度降序 · 截面日期 {data?.latest_date ?? '—'}</span>
              <span>共 {data?.total ?? rows.length} 只</span>
            </div>
            <table className="w-full border-collapse text-xs">
              <thead>
                <tr className="text-left text-[10px] text-muted">
                  <th className="px-2 py-1 font-medium">#</th>
                  <th className="px-2 py-1 font-medium">代码</th>
                  <th className="px-2 py-1 font-medium">名称</th>
                  <th className="px-2 py-1 font-medium">行业</th>
                  <th className="px-2 py-1 text-right font-medium">因子值</th>
                  <th className="px-2 py-1 text-right font-medium">适配度</th>
                  <th className="px-2 py-1 text-right font-medium">z-score</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row, index) => (
                  <tr key={row.symbol} className="border-t border-border/50 hover:bg-base/40">
                    <td className="px-2 py-1 text-[10px] text-muted">{index + 1}</td>
                    <td className="px-2 py-1 font-mono text-[11px] text-secondary">{row.symbol}</td>
                    <td className="px-2 py-1 text-secondary">{row.name}</td>
                    <td className="px-2 py-1 text-[10px] text-muted">{row.industry || '—'}</td>
                    <td className="px-2 py-1 text-right font-mono text-[11px] text-secondary">{fmt(row.factor_value)}</td>
                    <td className="px-2 py-1 text-right font-mono text-[11px] text-accent">{fmtPct(row.rank)}</td>
                    <td className="px-2 py-1 text-right font-mono text-[11px] text-muted">{fmt(row.zscore)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="border-t border-border px-4 py-2.5 text-[10px] leading-relaxed text-muted">
        适配度 = 方向对齐后的截面百分位（0–100%，越高越适配）；z-score 为因子原始值截面标准化。仅基于最新一期截面，仅供选股参考，不构成投资建议。
      </div>
    </Modal>
  )
}
