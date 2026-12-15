/**
 * α101 每日灰度排行 — 对 101 个 Alpha101 因子做「命中率 + 影响力」每日体检并排序。
 *
 * 命中率两个口径 (用户要求两者都要):
 *   - IC 方向命中率 (ic_pos): 逐日截面 IC 为正的占比
 *   - 多空胜率 (ls_win_rate): 方向对齐后多头组跑赢空头组的期数占比
 * 影响力口径 (用户要求多空累计收益):
 *   - 多空累计收益 (ls_cum_return): 方向对齐后每期多头-空头等权收益差的几何累计
 *
 * 后端按影响力降序返回, 前端支持点击列头重排 (null 恒排最后)。
 */
import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ChevronsUpDown, Filter, FlaskConical, RefreshCw, TrendingUp, Zap } from 'lucide-react'
import { api, type Alpha101RankItem } from '@/lib/api'
import { cn } from '@/lib/cn'
import { fmtPct, priceColorClass } from '@/lib/format'
import { Alpha101ScreenDialog } from './Alpha101ScreenDialog'

type SortKey = 'ic_mean' | 'ic_ir' | 'ic_pos' | 'ls_win_rate' | 'ls_cum_return'

const SORT_GETTERS: Record<SortKey, (item: Alpha101RankItem) => number | null> = {
  ic_mean: item => (item.ic_mean == null ? null : Math.abs(item.ic_mean)),
  ic_ir: item => item.ic_ir,
  ic_pos: item => item.ic_pos,
  ls_win_rate: item => item.ls_win_rate,
  ls_cum_return: item => item.ls_cum_return,
}

const COLUMNS: { key: SortKey; label: string; title: string }[] = [
  { key: 'ic_mean', label: 'IC 均值', title: '逐日截面 IC 的均值 (取绝对值排序)。|IC|≥0.02 且稳定即历史有效。' },
  { key: 'ic_ir', label: '稳定度 IR', title: 'IC 均值 ÷ IC 波动。≥0.3 值得关注, ≥0.5 相当稳定。' },
  { key: 'ic_pos', label: 'IC 方向命中率', title: '命中率口径一: 逐日 IC 为正的天数占比。50% 是抛硬币, 55%+ 不错。' },
  { key: 'ls_win_rate', label: '多空胜率', title: '命中率口径二: 方向对齐后多头组跑赢空头组的期数占比。' },
  { key: 'ls_cum_return', label: '多空累计收益', title: '影响力: 方向对齐后每期多头组-空头组等权收益差的几何累计。越大代表因子真实赚钱能力越强。' },
]

function SortableTh({ column, sortKey, sortAsc, onSort }: {
  column: { key: SortKey; label: string; title: string }
  sortKey: SortKey
  sortAsc: boolean
  onSort: (key: SortKey) => void
}) {
  const active = sortKey === column.key
  return (
    <th className="px-3 py-2.5 text-right">
      <button
        type="button"
        onClick={() => onSort(column.key)}
        title={column.title}
        className={cn(
          'inline-flex items-center justify-end gap-1 text-[11px] font-medium transition-colors',
          active ? 'text-accent' : 'text-muted hover:text-foreground',
        )}
      >
        {column.label}
        <ChevronsUpDown className={cn('h-3 w-3', active ? 'opacity-100' : 'opacity-50')} />
        {active && <span className="text-[9px]">{sortAsc ? '↑' : '↓'}</span>}
      </button>
    </th>
  )
}

export function Alpha101Rank() {
  const [sortKey, setSortKey] = useState<SortKey>('ls_cum_return')
  const [sortAsc, setSortAsc] = useState(false)
  const [screenItem, setScreenItem] = useState<Alpha101RankItem | null>(null)
  const days = 250
  const quantile = 0.2

  const query = useQuery({
    queryKey: ['alpha101-rank', days, quantile],
    queryFn: () => api.factorRankAlpha101Rank(days, quantile),
    staleTime: 60_000,
  })

  const applySort = (key: SortKey) => {
    if (key === sortKey) setSortAsc(v => !v)
    else { setSortKey(key); setSortAsc(false) }
  }

  const rows = useMemo(() => {
    const factors = query.data?.factors ?? []
    const getter = SORT_GETTERS[sortKey]
    const sorted = [...factors].sort((a, b) => {
      const va = getter(a)
      const vb = getter(b)
      if (va == null && vb == null) return 0
      if (va == null) return 1
      if (vb == null) return -1
      return sortAsc ? va - vb : vb - va
    })
    return sorted
  }, [query.data, sortKey, sortAsc])

  const stats = useMemo(() => {
    const factors = query.data?.factors ?? []
    const valid = factors.filter(f => f.ls_cum_return != null)
    const pos = valid.filter(f => f.ls_cum_return! > 0).length
    return {
      total: factors.length,
      valid,
      pos,
    }
  }, [query.data])

  return (
    <div className="flex h-full min-h-0 flex-col overflow-hidden rounded-card border border-border bg-surface/80">
      <div className="flex flex-wrap items-center gap-2 border-b border-border px-3 py-2.5">
        <TrendingUp className="h-4 w-4 text-accent" />
        <span className="text-sm font-semibold text-foreground">α101 每日灰度排行</span>
        <span className="text-[11px] text-muted">
          {query.data?.as_of ? `数据截至 ${query.data.as_of}` : '加载中…'} · 回看 {days} 交易日 · 多空各 {Math.round(quantile * 100)}%
        </span>
        <span className="ml-auto flex items-center gap-2">
          {query.isFetching && <span className="text-[10px] text-muted">计算中…</span>}
          <button
            type="button"
            onClick={() => query.refetch()}
            className="inline-flex items-center gap-1 rounded-btn border border-border px-2 py-1 text-[11px] text-secondary transition-colors hover:border-accent/40 hover:text-accent"
            title="重新计算当日排行 (101 个因子逐日 IC + 多空组合, 约需 1-3 分钟)"
          >
            <RefreshCw className={cn('h-3 w-3', query.isFetching && 'animate-spin')} />
            刷新
          </button>
        </span>
      </div>

      {query.isError && (
        <div className="m-3 rounded-btn border border-danger/30 bg-danger/10 px-3 py-2 text-sm text-danger">
          {String((query.error as Error).message)}
        </div>
      )}

      {query.isLoading && (
        <div className="p-8 text-center text-xs text-muted">
          正在对 101 个 α101 因子跑逐日 IC 诊断与多空组合回测，首次约需 1-3 分钟…
        </div>
      )}

      {!query.isLoading && !query.isError && rows.length > 0 && (
        <div className="min-h-0 flex-1 overflow-y-auto">
          {/* 顶部概览: 有效因子占比 + TOP5 */}
          <div className="flex flex-wrap items-center gap-x-5 gap-y-1 border-b border-border/60 px-3 py-2 text-[11px]">
            <span className="text-muted">
              有效因子 <span className="font-medium text-foreground">{stats.valid.length}</span> / {stats.total}
            </span>
            <span className="text-muted">
              多空累计收益为正 <span className={cn('font-medium', stats.pos > 0 ? 'text-bull' : 'text-muted')}>{stats.pos}</span>
            </span>
            <span className="text-muted">
              累计收益为正占比 <span className="font-medium text-foreground">{stats.total ? fmtPct(stats.pos / stats.total, 1) : '—'}</span>
            </span>
          </div>
          <table className="w-full border-collapse text-xs">
            <thead className="sticky top-0 z-10 bg-surface/95 backdrop-blur-sm">
              <tr className="border-b border-border text-muted">
                <th className="w-10 px-3 py-2.5 text-left text-[11px] font-medium">#</th>
                <th className="px-3 py-2.5 text-left text-[11px] font-medium">因子</th>
                <th className="px-3 py-2.5 text-left text-[11px] font-medium">方向</th>
                <th className="px-3 py-2.5 text-right text-[11px] font-medium">样本</th>
                {COLUMNS.map(col => (
                  <SortableTh key={col.key} column={col} sortKey={sortKey} sortAsc={sortAsc} onSort={applySort} />
                ))}
                <th className="w-20 px-3 py-2.5 text-right text-[11px] font-medium">操作</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((item, idx) => {
                const isTop = idx < 5 && item.ls_cum_return != null && item.ls_cum_return > 0
                return (
                  <tr
                    key={item.name}
                    className={cn(
                      'border-b border-border/40 transition-colors hover:bg-elevated/30',
                      isTop && 'bg-bull/[0.03]',
                    )}
                  >
                    <td className="px-3 py-2.5">
                      <span className={cn(
                        'inline-flex h-5 min-w-5 items-center justify-center rounded px-1 font-mono text-[10px]',
                        idx < 3 ? 'bg-accent/15 font-semibold text-accent' : 'text-muted',
                      )}>
                        {idx + 1}
                      </span>
                    </td>
                    <td className="px-3 py-2.5">
                      <div className="flex items-center gap-1.5">
                        <span className="font-mono text-[11px] font-medium text-foreground">{item.label}</span>
                        {item.needs_industry && (
                          <span className="rounded-btn bg-amber-400/10 px-1 py-0.5 text-[9px] text-amber-500" title="行业中性化因子">行业</span>
                        )}
                      </div>
                      <div className="mt-0.5 max-w-sm truncate text-[10px] leading-snug text-muted" title={`${item.description} · ${item.formula}`}>
                        {item.description || item.formula}
                      </div>
                    </td>
                    <td className="px-3 py-2.5">
                      {item.direction === 1 ? (
                        <span className="inline-flex items-center gap-0.5 rounded-btn bg-bull/10 px-1.5 py-0.5 text-[10px] font-medium text-bull" title="IC 均值为正: 因子值越大越看多">看多</span>
                      ) : item.direction === -1 ? (
                        <span className="inline-flex items-center gap-0.5 rounded-btn bg-bear/10 px-1.5 py-0.5 text-[10px] font-medium text-bear" title="IC 均值为负: 因子值越小越看多 (反向)">反向</span>
                      ) : (
                        <span className="text-[10px] text-muted">—</span>
                      )}
                    </td>
                    <td className="px-3 py-2.5 text-right font-mono text-[10px] text-muted">{item.obs}</td>
                    <td className="px-3 py-2.5 text-right font-mono">
                      <span className={priceColorClass(item.ic_mean)}>{item.ic_mean == null ? '—' : fmtPct(item.ic_mean)}</span>
                    </td>
                    <td className="px-3 py-2.5 text-right font-mono text-secondary">{item.ic_ir == null ? '—' : item.ic_ir.toFixed(3)}</td>
                    <td className="px-3 py-2.5 text-right font-mono text-foreground">{item.ic_pos == null ? '—' : fmtPct(item.ic_pos, 1)}</td>
                    <td className="px-3 py-2.5 text-right font-mono text-foreground">{item.ls_win_rate == null ? '—' : fmtPct(item.ls_win_rate, 1)}</td>
                    <td className={cn(
                      'px-3 py-2.5 text-right font-mono font-semibold',
                      priceColorClass(item.ls_cum_return),
                      item.ls_cum_return != null && Math.abs(item.ls_cum_return) > 0 && 'underline decoration-dotted underline-offset-2',
                    )} title="影响力: 多空组合几何累计收益">
                      {item.ls_cum_return == null ? '—' : fmtPct(item.ls_cum_return)}
                    </td>
                    <td className="px-3 py-2.5 text-right">
                      <button
                        type="button"
                        onClick={() => setScreenItem(item)}
                        className="inline-flex items-center gap-1 rounded-btn border border-accent/40 bg-accent/10 px-2 py-1 text-[10px] font-medium text-accent transition-colors hover:bg-accent/20"
                        title="按该因子当前最新截面筛出最适配个股 (方向沿用本行)"
                      >
                        <Filter className="h-3 w-3" />
                        筛股
                      </button>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}

      {!query.isLoading && !query.isError && rows.length === 0 && (
        <div className="p-8 text-center text-xs text-muted">暂无排行数据</div>
      )}

      <div className="flex items-center gap-1.5 border-t border-border px-3 py-2 text-[10px] text-muted">
        <FlaskConical className="h-3 w-3" />
        命中率 = IC 方向命中率 + 多空胜率；影响力 = 多空累计收益。方向按历史 IC 符号对齐（看多/反向）。默认按影响力降序。
        <Zap className="h-3 w-3" />
        前 3 名高亮，绿色标记为累计收益 ≤ 0 的失效因子。
      </div>

      {screenItem && (
        <Alpha101ScreenDialog
          key={screenItem.id}
          factorId={screenItem.id}
          label={screenItem.label}
          description={screenItem.description}
          formula={screenItem.formula}
          defaultDirection={screenItem.direction ?? 1}
          onClose={() => setScreenItem(null)}
        />
      )}
    </div>
  )
}
