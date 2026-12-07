import { Fragment, useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { RefreshCw, Filter } from 'lucide-react'
import * as echarts from 'echarts'
import { api, type FactorRankRow, type FactorRankPerformance, type FactorRankICRolling } from '@/lib/api'
import { PageHeader } from '@/components/PageHeader'
import { StockPreviewDialog } from '@/components/StockPreviewDialog'
import { useChartTheme } from '@/lib/theme'
import { cn } from '@/lib/cn'

function fmtScore(v: number | null | undefined) {
  if (v == null || Number.isNaN(Number(v))) return '--'
  return Number(v).toFixed(2)
}

function fmtPct(v: number | null | undefined, digits = 2) {
  if (v == null || Number.isNaN(Number(v))) return '--'
  return `${Number(v).toFixed(digits)}%`
}

function scoreColor(v: number | null | undefined) {
  if (v == null || Number.isNaN(Number(v))) return 'text-muted'
  if (v > 0.5) return 'text-emerald-500'
  if (v > 0) return 'text-emerald-400'
  if (v < -0.5) return 'text-red-500'
  if (v < 0) return 'text-red-400'
  return 'text-muted'
}

// 中国习惯：涨红跌绿
function pctColor(v: number | null | undefined) {
  if (v == null || Number.isNaN(Number(v))) return 'text-muted'
  if (v > 0) return 'text-red-500'
  if (v < 0) return 'text-emerald-500'
  return 'text-muted'
}

const STYLE_LABELS: { key: keyof Pick<FactorRankRow, '_score_动量' | '_score_质量' | '_score_成长' | '_score_价值' | '_score_规模' | '_score_低波动' | '_score_流动性' | '_score_技术' | '_score_舆情'>; label: string }[] = [
  { key: '_score_动量', label: '动量' },
  { key: '_score_质量', label: '质量' },
  { key: '_score_成长', label: '成长' },
  { key: '_score_价值', label: '价值' },
  { key: '_score_规模', label: '规模' },
  { key: '_score_低波动', label: '低波动' },
  { key: '_score_流动性', label: '流动性' },
  { key: '_score_技术', label: '技术' },
  { key: '_score_舆情', label: '舆情' },
]

function NavChart({ data }: { data: FactorRankPerformance }) {
  const ref = useRef<HTMLDivElement>(null)
  const t = useChartTheme()

  useEffect(() => {
    if (!ref.current || !data.nav.length) return
    const chart = echarts.init(ref.current)
    chart.setOption({
      backgroundColor: 'transparent',
      grid: { left: 40, right: 12, top: 30, bottom: 24 },
      legend: { top: 0, textStyle: { color: t.text, fontSize: 11 } },
      tooltip: { trigger: 'axis' },
      xAxis: {
        type: 'category',
        data: data.nav.map(p => p.date.slice(5)),
        axisLine: { lineStyle: { color: t.grid } },
        axisLabel: { color: t.text, fontSize: 10 },
      },
      yAxis: {
        type: 'value',
        scale: true,
        splitLine: { lineStyle: { color: t.grid } },
        axisLabel: { color: t.text, fontSize: 10 },
      },
      series: [
        {
          name: '多空中性',
          type: 'line',
          data: data.nav.map(p => p.value),
          showSymbol: false,
          lineStyle: { width: 2, color: '#ef4444' },
          itemStyle: { color: '#ef4444' },
          areaStyle: { color: 'rgba(239,68,68,0.08)' },
        },
        {
          name: '市场基准',
          type: 'line',
          data: data.benchmark.map(p => p.value),
          showSymbol: false,
          lineStyle: { width: 1.5, color: t.text, type: 'dashed' },
          itemStyle: { color: t.text },
        },
      ],
    })
    const onResize = () => chart.resize()
    window.addEventListener('resize', onResize)
    return () => {
      window.removeEventListener('resize', onResize)
      chart.dispose()
    }
  }, [data, t])

  return <div ref={ref} className="h-56 w-full" />
}

// 判定 → 文案颜色（信号质量语义：正向可信=绿、反向=红、噪声=灰）
function verdictColor(v: string) {
  if (v === '稳定正信号') return 'text-emerald-500'
  if (v === '弱正信号') return 'text-emerald-400'
  if (v === '稳定负信号') return 'text-red-500'
  if (v === '弱负信号') return 'text-red-400'
  return 'text-muted'
}

// 一致性/命中率 → 进度条颜色（>0.6 正向、<0.4 反向、中间灰）
function ratioColor(r: number | null | undefined) {
  if (r == null || Number.isNaN(Number(r))) return '#6b7280'
  if (r > 0.6) return '#10b981'
  if (r < 0.4) return '#ef4444'
  return '#6b7280'
}

function StabilityPanel({ data, loading }: { data?: FactorRankICRolling; loading: boolean }) {
  const summary = data?.summary ?? []

  if (loading) {
    return (
      <div className="rounded-lg border border-border bg-base p-4">
        <div className="text-xs text-secondary">因子稳定性诊断</div>
        <div className="mt-3 grid h-24 place-items-center text-sm text-muted">计算中…</div>
      </div>
    )
  }

  if (!data || summary.length === 0) {
    return (
      <div className="rounded-lg border border-border bg-base p-4">
        <div className="text-xs text-secondary">因子稳定性诊断</div>
        <div className="mt-3 grid h-24 place-items-center text-sm text-muted">暂无稳定性数据</div>
      </div>
    )
  }

  return (
    <div className="rounded-lg border border-border bg-base p-4">
      <div className="flex items-baseline justify-between gap-2">
        <div className="text-xs text-secondary">
          因子稳定性诊断（滚动 IC）
          <span className="ml-2 text-[10px] text-muted">
            {data.days} 交易日 / {data.freq === 'month' ? '按月' : '按季度'}切片 · 方向一致 = IC&gt;0 段占比 · 命中稳定 = 段内命中率&gt;0.5 段占比
          </span>
        </div>
      </div>

      <div className="mt-3 grid grid-cols-[64px_1fr_1fr_88px] items-center gap-x-3 gap-y-2 text-[11px]">
        {/* 表头 */}
        <div className="text-muted">因子</div>
        <div className="text-muted">方向一致</div>
        <div className="text-muted">命中稳定</div>
        <div className="text-right text-muted">判定</div>

        {summary.map(s => (
          <Fragment key={s.style}>
            <div className="text-secondary">{s.style}</div>
            <div className="flex items-center gap-2">
              <div className="h-1.5 w-full min-w-0 flex-1 overflow-hidden rounded-full bg-secondary/10">
                <div
                  className="h-1.5 rounded-full"
                  style={{ width: `${((s.pos_ratio ?? 0) * 100).toFixed(0)}%`, backgroundColor: ratioColor(s.pos_ratio) }}
                />
              </div>
              <span className="w-12 shrink-0 text-right font-mono text-[10px] text-muted">
                {s.pos_ratio == null ? '--' : `${(s.pos_ratio * 100).toFixed(0)}%`}
              </span>
            </div>
            <div className="flex items-center gap-2">
              <div className="h-1.5 w-full min-w-0 flex-1 overflow-hidden rounded-full bg-secondary/10">
                <div
                  className="h-1.5 rounded-full"
                  style={{ width: `${((s.hit_ratio ?? 0) * 100).toFixed(0)}%`, backgroundColor: ratioColor(s.hit_ratio) }}
                />
              </div>
              <span className="w-12 shrink-0 text-right font-mono text-[10px] text-muted">
                {s.hit_ratio == null ? '--' : `${(s.hit_ratio * 100).toFixed(0)}%`}
              </span>
            </div>
            <div className={cn('text-right font-medium', verdictColor(s.verdict))}>{s.verdict}</div>
          </Fragment>
        ))}
      </div>

      <p className="mt-3 text-[10px] text-muted">
        两者都高才视为稳定信号。方向一致反映因子收益方向是否跨时段恒定，命中稳定反映段内胜率是否可靠；仅单窗口 IC 高但分段漂移的因子（如低波动）会被判为噪声，不据此提权。
      </p>
    </div>
  )
}

export function FactorRank() {
  const [industry, setIndustry] = useState<string>('')
  const [limit, setLimit] = useState(100)
  const [preset, setPreset] = useState<string>('')
  const [previewSymbol, setPreviewSymbol] = useState<string | null>(null)
  const [previewName, setPreviewName] = useState<string>('')

  const { data: industriesData } = useQuery({
    queryKey: ['factor-rank-industries'],
    queryFn: api.factorRankIndustries,
  })

  const { data: presetsData } = useQuery({
    queryKey: ['factor-rank-presets'],
    queryFn: api.factorRankPresets,
  })

  const { data, isLoading, isFetching, refetch } = useQuery({
    queryKey: ['factor-rank', industry, limit, preset],
    queryFn: () => api.factorRank(industry || undefined, limit, preset || undefined),
  })

  const { data: perf } = useQuery({
    queryKey: ['factor-rank-performance', preset],
    queryFn: () => api.factorRankPerformance(120, 0.1, preset || undefined),
    staleTime: 10 * 60 * 1000,
  })

  const { data: icRolling, isLoading: icRollingLoading } = useQuery({
    queryKey: ['factor-rank-ic-rolling', preset],
    queryFn: () => api.factorRankICRolling(250, 'month', preset || undefined),
    staleTime: 10 * 60 * 1000,
  })

  const industries = useMemo(() => industriesData?.industries ?? [], [industriesData])
  const presets = useMemo(() => Object.keys(presetsData?.presets ?? {}), [presetsData])
  const rows = data?.rows ?? []
  const m = perf?.metrics

  return (
    <div className="flex min-h-full flex-col gap-4 p-4 md:p-6">
      <PageHeader
        title="量化投研排名"
        subtitle="多因子综合评分 · 9 风格因子加权（动量/质量/成长/价值/规模/低波动/流动性/技术/舆情）"
        titleExtra={data?.data_date ? (
          <span className="rounded-md bg-info/10 px-2 py-0.5 text-[10px] text-info">{data.data_date}</span>
        ) : undefined}
        right={
          <button
            onClick={() => refetch()}
            className="flex items-center gap-1.5 rounded-md border border-border px-3 py-1.5 text-xs text-secondary hover:bg-secondary/5"
          >
            <RefreshCw className={cn('h-3.5 w-3.5', isFetching && 'animate-spin')} />
            刷新
          </button>
        }
      />

      {/* 组合绩效区 */}
      {m && m.days > 0 && (
        <div className="grid gap-4 lg:grid-cols-[260px_1fr]">
          {/* 指标卡片 */}
          <div className="grid grid-cols-2 gap-2">
            {[
              { label: 'Alpha(年化超额)', value: fmtPct(m.alpha_annual * 100), color: pctColor(m.alpha_annual) },
              { label: 'Beta(市场敞口)', value: m.beta.toFixed(2), color: 'text-foreground' },
              { label: 'Sharpe(夏普)', value: m.sharpe.toFixed(2), color: scoreColor(m.sharpe) },
              { label: '年化收益', value: fmtPct(m.annual_return * 100), color: pctColor(m.annual_return) },
              { label: '累计收益', value: fmtPct(m.total_return * 100), color: pctColor(m.total_return) },
              { label: '最大回撤', value: fmtPct(m.max_drawdown * 100), color: pctColor(m.max_drawdown) },
            ].map(c => (
              <div key={c.label} className="rounded-lg border border-border bg-base p-3">
                <div className="text-[10px] text-muted">{c.label}</div>
                <div className={cn('mt-1 font-mono text-base font-medium', c.color)}>{c.value}</div>
              </div>
            ))}
          </div>
          {/* 净值曲线 */}
          <div className="rounded-lg border border-border bg-base p-3">
            <div className="mb-2 text-xs text-secondary">
              多空市场中性净值（做多 top 10% / 做空 bottom 10%，T日选股 T+1持有，近 {m.days} 交易日）
            </div>
            <NavChart data={perf!} />
          </div>
        </div>
      )}

      {/* 权重说明 */}
      {perf?.weights && (
        <div className="flex flex-wrap items-center gap-2 rounded-lg border border-border bg-base px-3 py-2 text-[11px] text-muted">
          <span className="text-secondary">风格权重</span>
          {Object.entries(perf.weights).map(([k, v]) => (
            <span key={k} className="rounded bg-secondary/5 px-1.5 py-0.5">
              {k} {(v * 100).toFixed(0)}%
            </span>
          ))}
        </div>
      )}

      {/* 因子稳定性诊断 */}
      <StabilityPanel data={icRolling} loading={icRollingLoading} />

      {/* 筛选条 */}
      <div className="flex flex-wrap items-center gap-3">
        <div className="flex items-center gap-2">
          <span className="text-xs text-muted">权重</span>
          <select
            value={preset}
            onChange={e => setPreset(e.target.value)}
            className="rounded-md border border-border bg-base px-2 py-1.5 text-xs text-foreground"
          >
            <option value="">默认(均衡)</option>
            {presets.map(p => (
              <option key={p} value={p}>{p}</option>
            ))}
          </select>
        </div>
        <div className="flex items-center gap-2">
          <Filter className="h-3.5 w-3.5 text-muted" />
          <select
            value={industry}
            onChange={e => setIndustry(e.target.value)}
            className="rounded-md border border-border bg-base px-2 py-1.5 text-xs text-foreground"
          >
            <option value="">全部行业</option>
            {industries.map(ind => (
              <option key={ind} value={ind}>{ind}</option>
            ))}
          </select>
        </div>
        <div className="flex items-center gap-2">
          <span className="text-xs text-muted">Top</span>
          <select
            value={limit}
            onChange={e => setLimit(Number(e.target.value))}
            className="rounded-md border border-border bg-base px-2 py-1.5 text-xs text-foreground"
          >
            {[50, 100, 200, 300, 500].map(n => (
              <option key={n} value={n}>{n}</option>
            ))}
          </select>
        </div>
        {data && (
          <span className="text-xs text-muted">共 {data.count} 只</span>
        )}
      </div>

      {/* 排名表 */}
      <div className="overflow-x-auto rounded-lg border border-border">
        {isLoading ? (
          <div className="grid h-64 place-items-center text-sm text-muted">加载中…</div>
        ) : rows.length === 0 ? (
          <div className="grid h-64 place-items-center text-sm text-muted">
            {industry ? `「${industry}」暂无数据` : '暂无数据'}
          </div>
        ) : (
          <table className="w-full text-xs">
            <thead>
              <tr className="border-b border-border text-left text-[10px] text-muted">
                <th className="px-3 py-2 font-normal">排名</th>
                <th className="px-3 py-2 font-normal">代码</th>
                <th className="px-3 py-2 font-normal">名称</th>
                <th className="px-3 py-2 font-normal">行业</th>
                <th className="px-3 py-2 text-right font-normal">综合得分</th>
                <th className="px-3 py-2 text-right font-normal">涨跌幅</th>
                {STYLE_LABELS.map(g => (
                  <th key={g.key} className="px-3 py-2 text-right font-normal">{g.label}</th>
                ))}
                <th className="px-3 py-2 text-right font-normal">ROE</th>
                <th className="px-3 py-2 text-right font-normal">净利增速</th>
              </tr>
            </thead>
            <tbody>
              {rows.map(row => (
                <tr
                  key={row.symbol}
                  className="cursor-pointer border-b border-border/50 transition-colors hover:bg-secondary/5"
                  onClick={() => { setPreviewSymbol(row.symbol); setPreviewName(row.name ?? '') }}
                >
                  <td className="px-3 py-1.5">
                    <span className={cn('font-mono', row.rank <= 3 ? 'font-medium text-amber-500' : 'text-secondary')}>
                      {row.rank}
                    </span>
                  </td>
                  <td className="px-3 py-1.5 font-mono">{row.symbol}</td>
                  <td className="px-3 py-1.5">{row.name ?? '—'}</td>
                  <td className="px-3 py-1.5 text-secondary">{row.industry ?? '—'}</td>
                  <td className={cn('px-3 py-1.5 text-right font-mono font-medium', scoreColor(row.composite_score))}>
                    {fmtScore(row.composite_score)}
                  </td>
                  <td className={cn('px-3 py-1.5 text-right font-mono', pctColor(row.change_pct))}>
                    {fmtPct(row.change_pct)}
                  </td>
                  {STYLE_LABELS.map(g => (
                    <td key={g.key} className={cn('px-3 py-1.5 text-right font-mono', scoreColor(row[g.key]))}>
                      {fmtScore(row[g.key])}
                    </td>
                  ))}
                  <td className="px-3 py-1.5 text-right font-mono text-secondary">{fmtPct(row.roe_latest)}</td>
                  <td className={cn('px-3 py-1.5 text-right font-mono', pctColor(row.net_income_yoy_latest))}>
                    {fmtPct(row.net_income_yoy_latest)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      <p className="text-[10px] text-muted">
        综合得分 = 9 风格因子加权（含舆情，权重见上方「风格权重」或切换预设方案），风格内因子等权、截面 z 分标准化。舆情因子来自人气榜与研报评级，覆盖率有限、缺失填中性。点击任意一行可查看个股日K与成交详情。
      </p>

      <StockPreviewDialog
        symbol={previewSymbol}
        name={previewName}
        onClose={() => setPreviewSymbol(null)}
        onNavigate={(sym, n) => { setPreviewSymbol(sym); setPreviewName(n ?? '') }}
      />
    </div>
  )
}
