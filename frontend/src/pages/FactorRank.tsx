import { Fragment, useEffect, useMemo, useRef, useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { RefreshCw, Filter, Play, Rocket } from 'lucide-react'
import * as echarts from 'echarts'
import { api, type FactorRankRow, type FactorRankICRolling, type FactorRankLiveReplayResult, type FactorRankLiveHedged, type FactorRankLiveTimeline, type PaperHolding, type PaperFill, type PaperOrder } from '@/lib/api'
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

const STYLE_LABELS: { key: keyof Pick<FactorRankRow, '_score_动量' | '_score_质量' | '_score_价值' | '_score_低波动' | '_score_交易活跃度' | '_score_舆情' | '_score_预期' | '_score_资金' | '_score_事件' | '_score_筹码' | '_score_红利'>; label: string }[] = [
  { key: '_score_动量', label: '动量' },
  { key: '_score_质量', label: '质量' },
  { key: '_score_价值', label: '价值' },
  { key: '_score_低波动', label: '低波动' },
  { key: '_score_交易活跃度', label: '交易活跃度' },
  { key: '_score_舆情', label: '舆情' },
  { key: '_score_预期', label: '预期' },
  { key: '_score_资金', label: '资金' },
  { key: '_score_事件', label: '事件' },
  { key: '_score_筹码', label: '筹码' },
  { key: '_score_红利', label: '红利' },
]

function NavChart({ nav, benchmark, name }: { nav: { date: string; value: number }[]; benchmark: { date: string; value: number }[]; name: string }) {
  const ref = useRef<HTMLDivElement>(null)
  const t = useChartTheme()

  useEffect(() => {
    if (!ref.current || !nav.length) return
    const chart = echarts.init(ref.current)
    chart.setOption({
      backgroundColor: 'transparent',
      grid: { left: 40, right: 12, top: 30, bottom: 24 },
      legend: { top: 0, textStyle: { color: t.text, fontSize: 11 } },
      tooltip: { trigger: 'axis' },
      xAxis: {
        type: 'category',
        data: nav.map(p => p.date.slice(5)),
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
          name,
          type: 'line',
          data: nav.map(p => p.value),
          showSymbol: false,
          lineStyle: { width: 2, color: '#ef4444' },
          itemStyle: { color: '#ef4444' },
          areaStyle: { color: 'rgba(239,68,68,0.08)' },
        },
        {
          name: '市场基准',
          type: 'line',
          data: benchmark.map(p => p.value),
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
  }, [nav, benchmark, name, t])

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

// 宏观流动性状态 → 文案颜色 (中国习惯: 宽松=利好权益=红, 收紧=利空=绿)
function regimeColor(r: string) {
  if (r.includes('宽松')) return 'text-red-500'
  if (r.includes('收紧')) return 'text-emerald-500'
  return 'text-muted'
}

function MacroPanel() {
  const { data: macro, isLoading } = useQuery({
    queryKey: ['factor-rank-macro'],
    queryFn: api.factorRankMacro,
    staleTime: 60 * 60 * 1000,
  })
  const ref = useRef<HTMLDivElement>(null)
  const t = useChartTheme()

  useEffect(() => {
    if (!ref.current || !macro?.series?.length) return
    // 取最近 72 个月 (6 年) 便于看清流动性周期
    const s = macro.series.slice(-72)
    const chart = echarts.init(ref.current)
    chart.setOption({
      backgroundColor: 'transparent',
      grid: { left: 40, right: 12, top: 30, bottom: 24 },
      legend: { top: 0, textStyle: { color: t.text, fontSize: 11 } },
      tooltip: { trigger: 'axis' },
      xAxis: {
        type: 'category',
        data: s.map(p => p.日期),
        axisLine: { lineStyle: { color: t.grid } },
        axisLabel: { color: t.text, fontSize: 10, interval: 11 },
      },
      yAxis: {
        type: 'value',
        scale: true,
        axisLabel: { color: t.text, fontSize: 10, formatter: '{value}%' },
        splitLine: { lineStyle: { color: t.grid } },
      },
      series: [
        { name: 'M2同比', type: 'line', data: s.map(p => p.M2同比), showSymbol: false, lineStyle: { width: 2, color: '#ef4444' }, itemStyle: { color: '#ef4444' } },
        { name: 'M1同比', type: 'line', data: s.map(p => p.M1同比), showSymbol: false, lineStyle: { width: 1.5, color: '#f59e0b' }, itemStyle: { color: '#f59e0b' } },
        { name: 'CPI同比', type: 'line', data: s.map(p => p.CPI同比), showSymbol: false, lineStyle: { width: 1.5, color: '#3b82f6' }, itemStyle: { color: '#3b82f6' } },
        { name: 'GDP同比', type: 'line', data: s.map(p => p.GDP同比), showSymbol: false, lineStyle: { width: 1.2, color: '#8b5cf6', type: 'dashed' }, itemStyle: { color: '#8b5cf6' } },
      ],
    })
    const onResize = () => chart.resize()
    window.addEventListener('resize', onResize)
    return () => {
      window.removeEventListener('resize', onResize)
      chart.dispose()
    }
  }, [macro, t])

  const latest = macro?.latest
  const regime = macro?.regime
  const sc = regime?.scissors

  return (
    <div className="rounded-lg border border-border bg-base p-4">
      <div className="flex items-baseline justify-between gap-2">
        <div className="text-xs text-secondary">
          宏观流动性
          {latest && (
            <span className="ml-2 text-[10px] text-muted">最新 {latest.日期} · 市场 beta / 风格切换择时参考（非截面因子）</span>
          )}
        </div>
        {regime && (
          <span className={cn('rounded-md bg-secondary/5 px-2 py-0.5 text-xs font-medium', regimeColor(regime.regime))}>
            {regime.regime}
          </span>
        )}
      </div>

      {isLoading ? (
        <div className="mt-3 grid h-24 place-items-center text-sm text-muted">加载中…</div>
      ) : !latest ? (
        <div className="mt-3 grid h-24 place-items-center text-sm text-muted">宏观数据源不可用（本地 aksource /macro）</div>
      ) : (
        <div className="mt-3 grid gap-4 lg:grid-cols-[220px_1fr]">
          {/* 指标卡片 */}
          <div className="grid grid-cols-2 gap-2">
            {[
              { label: 'M2同比(货币和准货币)', value: fmtPct(latest.M2同比), color: 'text-foreground' },
              { label: 'M1同比(货币)', value: fmtPct(latest.M1同比), color: 'text-foreground' },
              { label: 'M0同比(流通现金)', value: fmtPct(latest.M0同比), color: 'text-foreground' },
              { label: 'M1-M2剪刀差', value: sc == null ? '--' : `${sc > 0 ? '+' : ''}${sc.toFixed(2)}%`, color: pctColor(sc) },
              { label: 'CPI同比', value: fmtPct(latest.CPI同比), color: 'text-foreground' },
              { label: 'GDP同比', value: fmtPct(latest.GDP同比), color: 'text-foreground' },
            ].map(c => (
              <div key={c.label} className="rounded-lg border border-border bg-base p-2.5">
                <div className="text-[10px] text-muted">{c.label}</div>
                <div className={cn('mt-0.5 font-mono text-sm font-medium', c.color)}>{c.value}</div>
              </div>
            ))}
          </div>
          {/* 序列图 */}
          <div>
            <div className="mb-2 text-[10px] text-muted">
              近 6 年月频序列 · M2 同比加速=放水(利好权益)、收紧=枯竭(压制权益)；M1-M2 剪刀差收窄=资金活化改善
            </div>
            <div ref={ref} className="h-52 w-full" />
          </div>
        </div>
      )}

      {macro?.note && (
        <p className="mt-3 text-[10px] text-muted">{macro.note}</p>
      )}
    </div>
  )
}

// 避险状态 → 文案颜色 (中国习惯: 避险升温=风险偏好回落=绿, 降温=风险偏好回升=红)
function goldRegimeColor(r: string) {
  if (r.includes('升温')) return 'text-emerald-500'
  if (r.includes('降温')) return 'text-red-500'
  return 'text-muted'
}

function GoldPanel() {
  const { data: gold, isLoading } = useQuery({
    queryKey: ['factor-rank-gold'],
    queryFn: api.factorRankGold,
    staleTime: 60 * 60 * 1000,
  })
  const ref = useRef<HTMLDivElement>(null)
  const t = useChartTheme()

  useEffect(() => {
    if (!ref.current || !gold?.series?.length) return
    // 最近 250 个交易日 (约 1 年)
    const s = gold.series.slice(-250)
    const chart = echarts.init(ref.current)
    chart.setOption({
      backgroundColor: 'transparent',
      grid: { left: 48, right: 12, top: 30, bottom: 24 },
      legend: { top: 0, textStyle: { color: t.text, fontSize: 11 } },
      tooltip: { trigger: 'axis' },
      xAxis: {
        type: 'category',
        data: s.map(p => p.日期),
        axisLine: { lineStyle: { color: t.grid } },
        axisLabel: { color: t.text, fontSize: 10, interval: 30 },
      },
      yAxis: {
        type: 'value',
        scale: true,
        axisLabel: { color: t.text, fontSize: 10 },
        splitLine: { lineStyle: { color: t.grid } },
      },
      series: [
        { name: 'COMEX黄金', type: 'line', data: s.map(p => p.收盘), showSymbol: false, lineStyle: { width: 2, color: '#f59e0b' }, itemStyle: { color: '#f59e0b' }, areaStyle: { color: 'rgba(245,158,11,0.08)' } },
      ],
    })
    const onResize = () => chart.resize()
    window.addEventListener('resize', onResize)
    return () => {
      window.removeEventListener('resize', onResize)
      chart.dispose()
    }
  }, [gold, t])

  const latest = gold?.latest
  const regime = gold?.regime

  return (
    <div className="rounded-lg border border-border bg-base p-4">
      <div className="flex items-baseline justify-between gap-2">
        <div className="text-xs text-secondary">
          黄金 / 避险
          {latest && (
            <span className="ml-2 text-[10px] text-muted">最新 {latest.日期} · 避险/实际利率代理，风格切换择时参考（非截面因子）</span>
          )}
        </div>
        {regime && (
          <span className={cn('rounded-md bg-secondary/5 px-2 py-0.5 text-xs font-medium', goldRegimeColor(regime.regime))}>
            {regime.regime}
          </span>
        )}
      </div>

      {isLoading ? (
        <div className="mt-3 grid h-24 place-items-center text-sm text-muted">加载中…</div>
      ) : !latest ? (
        <div className="mt-3 grid h-24 place-items-center text-sm text-muted">黄金数据源不可用（本地 aksource /gold）</div>
      ) : (
        <div className="mt-3 grid gap-4 lg:grid-cols-[220px_1fr]">
          <div className="grid grid-cols-2 gap-2">
            {[
              { label: 'COMEX金价(美元/盎司)', value: latest.收盘 == null ? '--' : latest.收盘.toFixed(1), color: 'text-foreground' },
              { label: '20日动量', value: fmtPct(latest['20日动量']), color: pctColor(latest['20日动量']) },
              { label: '60日动量', value: fmtPct(latest['60日动量']), color: pctColor(latest['60日动量']) },
            ].map(c => (
              <div key={c.label} className="rounded-lg border border-border bg-base p-2.5">
                <div className="text-[10px] text-muted">{c.label}</div>
                <div className={cn('mt-0.5 font-mono text-sm font-medium', c.color)}>{c.value}</div>
              </div>
            ))}
            <div className="col-span-2 rounded-lg border border-border bg-base p-2.5">
              <div className="text-[10px] text-muted">避险解读</div>
              <div className="mt-0.5 text-[11px] text-secondary">
                {regime?.m60 != null && regime.m60 > 0 ? '金价上行，避险情绪升温，减配高 beta/题材' : regime?.m60 != null ? '金价下行，风险偏好回升' : '—'}
              </div>
            </div>
          </div>
          <div>
            <div className="mb-2 text-[10px] text-muted">近 1 年 COMEX 黄金日线（美元/盎司）</div>
            <div ref={ref} className="h-52 w-full" />
          </div>
        </div>
      )}

      {gold?.note && (
        <p className="mt-3 text-[10px] text-muted">{gold.note}</p>
      )}
    </div>
  )
}

// 实盘拟合 — 时间线预设 (调仓周期 × 持有期, 全量跑对比)
// 持有期只有大于调仓周期才会约束换仓 (否则每次调仓都满足持有期, 等于换仓制)。
// 故「持有期」维度用 > 调仓周期 的值来体现其效果。
const LIVE_TIMELINES: FactorRankLiveTimeline[] = [
  { label: '日频换仓', rebalance: 1, holding: 0 },
  { label: '周频换仓', rebalance: 5, holding: 0 },
  { label: '双周换仓', rebalance: 10, holding: 0 },
  { label: '月频换仓', rebalance: 21, holding: 0 },
  { label: '周频·持有10日', rebalance: 5, holding: 10 },
  { label: '周频·持有21日', rebalance: 5, holding: 21 },
]

const LIVE_COLORS = ['#ef4444', '#f59e0b', '#10b981', '#3b82f6', '#8b5cf6', '#ec4899']

type HedgeMode = 'long' | 'short' | 'hedged' | 'hedged_ic' | 'hedged_im'

// 按对冲模式取对应净值/指标对象 (ic/im 指数未同步时后端不返回 → null)
function hedgeOf(r: FactorRankLiveReplayResult, mode: HedgeMode): FactorRankLiveHedged | null {
  if (mode === 'short') return r.short ?? null
  if (mode === 'hedged') return r.hedged
  if (mode === 'hedged_ic') return r.hedged_ic ?? null
  if (mode === 'hedged_im') return r.hedged_im ?? null
  return null
}

function LiveChart({ results, mode = 'long' }: { results: FactorRankLiveReplayResult[]; mode?: HedgeMode }) {
  const ref = useRef<HTMLDivElement>(null)
  const t = useChartTheme()

  useEffect(() => {
    if (!ref.current || results.length === 0) return
    const firstNav = mode === 'long' ? results[0].nav : (hedgeOf(results[0], mode)?.nav ?? [])
    if (!firstNav.length) return
    const chart = echarts.init(ref.current)
    const dates = firstNav.map(p => p.date.slice(5))
    const series: any[] = results.map((r, i) => {
      const nav = mode === 'long' ? r.nav : (hedgeOf(r, mode)?.nav ?? [])
      return {
        name: r.label,
        type: 'line',
        data: nav.map(p => p.value),
        showSymbol: false,
        lineStyle: { width: 1.8, color: LIVE_COLORS[i % LIVE_COLORS.length] },
        itemStyle: { color: LIVE_COLORS[i % LIVE_COLORS.length] },
      }
    })
    if (mode === 'long') {
      series.push({
        name: '市场基准',
        type: 'line',
        data: results[0].benchmark.map(p => p.value),
        showSymbol: false,
        lineStyle: { width: 1.2, color: t.text, type: 'dashed' },
        itemStyle: { color: t.text },
      })
    } else {
      series.push({
        name: '零超额(1.0)',
        type: 'line',
        data: firstNav.map(() => 1.0),
        showSymbol: false,
        lineStyle: { width: 1.2, color: t.text, type: 'dashed' },
        itemStyle: { color: t.text },
      })
    }
    chart.setOption({
      backgroundColor: 'transparent',
      grid: { left: 46, right: 12, top: 34, bottom: 24 },
      legend: { top: 0, textStyle: { color: t.text, fontSize: 10 } },
      tooltip: { trigger: 'axis' },
      xAxis: {
        type: 'category',
        data: dates,
        axisLine: { lineStyle: { color: t.grid } },
        axisLabel: { color: t.text, fontSize: 10 },
      },
      yAxis: {
        type: 'value',
        scale: true,
        splitLine: { lineStyle: { color: t.grid } },
        axisLabel: { color: t.text, fontSize: 10 },
      },
      series,
    })
    const onResize = () => chart.resize()
    window.addEventListener('resize', onResize)
    return () => {
      window.removeEventListener('resize', onResize)
      chart.dispose()
    }
  }, [results, t, mode])

  return <div ref={ref} className="h-64 w-full" />
}

function LiveAccountDetail({ account }: { account: string }) {
  const { data: ov } = useQuery({
    queryKey: ['factor-rank-live-overview', account],
    queryFn: () => api.paperOverview(account),
    staleTime: 15 * 1000,
    refetchInterval: 30 * 1000,
  })
  const { data: tradesData } = useQuery({
    queryKey: ['factor-rank-live-trades', account],
    queryFn: () => api.paperTrades(account),
    staleTime: 15 * 1000,
    refetchInterval: 30 * 1000,
  })
  const { data: ordersData } = useQuery({
    queryKey: ['factor-rank-live-orders', account],
    queryFn: () => api.paperOrders(undefined, account),
    staleTime: 15 * 1000,
    refetchInterval: 30 * 1000,
  })

  const holdings: PaperHolding[] = ov?.holdings ?? []
  const fills: PaperFill[] = tradesData?.fills ?? []
  const pending: PaperOrder[] = (ordersData?.orders ?? []).filter(o => o.status === 'pending')

  const [previewSymbol, setPreviewSymbol] = useState<string | null>(null)

  const allSymbols = useMemo(() => {
    const s = new Set<string>()
    holdings.forEach(h => s.add(h.symbol))
    pending.forEach(o => s.add(o.symbol))
    fills.forEach(f => f.symbol && s.add(f.symbol))
    return [...s].sort()
  }, [holdings, pending, fills])

  const { data: namesData } = useQuery({
    queryKey: ['factor-rank-live-names', account, allSymbols.join(',')],
    queryFn: () => api.instrumentNames(allSymbols),
    enabled: allSymbols.length > 0,
    staleTime: 60 * 1000,
  })
  const names: Record<string, string> = namesData?.names ?? {}
  const symName = (symbol: string) => names[symbol] ?? ''

  return (
    <div className="mt-3 space-y-3 border-t border-border/50 pt-3">
      {/* 概览 */}
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-muted">
        <span className="font-mono text-secondary">{account}</span>
        <span>现金 <span className="font-mono text-foreground">{ov?.cash != null ? ov.cash.toLocaleString() : '--'}</span></span>
        <span>市值 <span className="font-mono text-foreground">{ov?.market_value != null ? ov.market_value.toLocaleString() : '--'}</span></span>
        <span>总资产 <span className="font-mono text-foreground">{ov?.total != null ? ov.total.toLocaleString() : '--'}</span></span>
        <span>待成交 <span className={cn('font-mono', pending.length ? 'text-amber-500' : 'text-foreground')}>{pending.length} 笔</span></span>
      </div>

      {/* 待成交订单 */}
      {pending.length > 0 && (
        <div>
          <div className="mb-1 text-[10px] text-muted">待成交订单（{pending.length}）</div>
          <div className="mb-1 text-[10px] text-muted/70">「次日开盘」单将在下一交易日 15:35 结算管道按当日开盘价撮合，成交后转入下方成交记录。</div>
          <div className="max-h-40 overflow-y-auto">
            <table className="w-full text-[11px]">
              <thead>
                <tr className="border-b border-border text-left text-[10px] text-muted">
                  <th className="px-2 py-1 font-normal">方向</th>
                  <th className="px-2 py-1 font-normal">代码</th>
                  <th className="px-2 py-1 text-right font-normal">数量</th>
                  <th className="px-2 py-1 font-normal">类型</th>
                  <th className="px-2 py-1 font-normal">下单时间</th>
                </tr>
              </thead>
              <tbody>
                {pending.map(o => (
                  <tr key={o.id} className="border-b border-border/50">
                    <td className={cn('px-2 py-1 font-medium', o.side === 'buy' ? 'text-red-500' : 'text-emerald-500')}>{o.side === 'buy' ? '买入' : '卖出'}</td>
                    <td className="px-2 py-1">
                      <button
                        onClick={() => setPreviewSymbol(o.symbol)}
                        className="group inline-flex items-center gap-1.5 text-left"
                        title="点击查看行情"
                      >
                        <span className="font-mono text-accent group-hover:underline">{o.symbol}</span>
                        {symName(o.symbol) && <span className="text-muted">{symName(o.symbol)}</span>}
                      </button>
                    </td>
                    <td className="px-2 py-1 text-right font-mono">{o.qty.toLocaleString()}</td>
                    <td className="px-2 py-1">{o.order_type === 'next_open' ? '次日开盘' : o.order_type}</td>
                    <td className="px-2 py-1 font-mono text-muted">{o.created_at.slice(0, 16).replace('T', ' ')}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* 当前持仓 */}
      <div>
        <div className="mb-1 text-[10px] text-muted">当前持仓（{holdings.length}）</div>
        {holdings.length > 0 ? (
          <div className="max-h-48 overflow-y-auto">
            <table className="w-full text-[11px]">
              <thead>
                <tr className="border-b border-border text-left text-[10px] text-muted">
                  <th className="px-2 py-1 font-normal">代码</th>
                  <th className="px-2 py-1 text-right font-normal">数量</th>
                  <th className="px-2 py-1 text-right font-normal">成本</th>
                  <th className="px-2 py-1 text-right font-normal">现价</th>
                  <th className="px-2 py-1 text-right font-normal">市值</th>
                  <th className="px-2 py-1 text-right font-normal">占比</th>
                  <th className="px-2 py-1 text-right font-normal">盈亏</th>
                </tr>
              </thead>
              <tbody>
                {holdings.map(h => (
                  <tr key={h.symbol} className="border-b border-border/50">
                    <td className="px-2 py-1">
                      <button
                        onClick={() => setPreviewSymbol(h.symbol)}
                        className="group inline-flex items-center gap-1.5 text-left"
                        title="点击查看行情"
                      >
                        <span className="font-mono text-accent group-hover:underline">{h.symbol}</span>
                        {symName(h.symbol) && <span className="text-muted">{symName(h.symbol)}</span>}
                      </button>
                    </td>
                    <td className="px-2 py-1 text-right font-mono">{h.qty.toLocaleString()}</td>
                    <td className="px-2 py-1 text-right font-mono">{h.avg_cost.toFixed(2)}</td>
                    <td className="px-2 py-1 text-right font-mono">{h.last_price.toFixed(2)}</td>
                    <td className="px-2 py-1 text-right font-mono">{h.market_value.toLocaleString()}</td>
                    <td className="px-2 py-1 text-right font-mono text-muted">{fmtPct(ov?.market_value ? (h.market_value / ov.market_value) * 100 : 0)}</td>
                    <td className={cn('px-2 py-1 text-right font-mono', pctColor(h.pnl))}>
                      {h.pnl.toLocaleString()}
                      <span className="opacity-70">（{fmtPct(h.pnl_pct)}）</span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <div className="text-[11px] text-muted">暂无持仓（买单待次日开盘成交）</div>
        )}
      </div>

      {/* 成交记录 */}
      <div>
        <div className="mb-1 text-[10px] text-muted">买卖成交记录（{fills.length}）</div>
        {fills.length > 0 ? (
          <div className="max-h-48 overflow-y-auto">
            <table className="w-full text-[11px]">
              <thead>
                <tr className="border-b border-border text-left text-[10px] text-muted">
                  <th className="px-2 py-1 font-normal">日期</th>
                  <th className="px-2 py-1 font-normal">方向</th>
                  <th className="px-2 py-1 font-normal">代码</th>
                  <th className="px-2 py-1 text-right font-normal">数量</th>
                  <th className="px-2 py-1 text-right font-normal">成交价</th>
                </tr>
              </thead>
              <tbody>
                {fills.slice(0, 100).map((f, i) => (
                  <tr key={`${f.seq}-${i}`} className="border-b border-border/50">
                    <td className="px-2 py-1 font-mono text-secondary">{f.date}</td>
                    <td className={cn('px-2 py-1 font-medium', f.side === 'buy' ? 'text-red-500' : f.side === 'sell' ? 'text-emerald-500' : 'text-muted')}>
                      {f.side === 'buy' ? '买入' : f.side === 'sell' ? '卖出' : f.side}
                    </td>
                    <td className="px-2 py-1">
                      <button
                        onClick={() => setPreviewSymbol(f.symbol)}
                        className="group inline-flex items-center gap-1.5 text-left"
                        title="点击查看行情"
                      >
                        <span className="font-mono text-accent group-hover:underline">{f.symbol}</span>
                        {symName(f.symbol) && <span className="text-muted">{symName(f.symbol)}</span>}
                      </button>
                    </td>
                    <td className="px-2 py-1 text-right font-mono">{f.qty?.toLocaleString() ?? '--'}</td>
                    <td className="px-2 py-1 text-right font-mono">{f.price != null ? f.price.toFixed(2) : '--'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <div className="text-[11px] text-muted">暂无成交记录</div>
        )}
      </div>

      <StockPreviewDialog
        symbol={previewSymbol}
        name={previewSymbol ? symName(previewSymbol) : ''}
        onClose={() => setPreviewSymbol(null)}
      />
    </div>
  )
}

function LiveFitPanel({ preset }: { preset: string }) {
  const [topN, setTopN] = useState(10)
  const [days, setDays] = useState(250)
  const [initialCash, setInitialCash] = useState(1_000_000)
  const [rebalance, setRebalance] = useState(5)
  const [holding, setHolding] = useState(0)
  const [sizeValue, setSizeValue] = useState(50_000)
  const [maxSwitches, setMaxSwitches] = useState(2)
  const [tradeTimeline, setTradeTimeline] = useState(0)
  const [hedgeMode, setHedgeMode] = useState<HedgeMode>('long')
  const [liveAccount, setLiveAccount] = useState<string | null>(null)

  const replay = useMutation({
    mutationFn: () => api.factorRankLiveReplay({
      preset: preset || undefined,
      top_n: topN,
      days,
      initial_cash: initialCash,
      timelines: LIVE_TIMELINES,
    }),
  })

  const start = useMutation({
    mutationFn: () => api.factorRankLiveStart({
      preset: preset || undefined,
      top_n: topN,
      rebalance_days: rebalance,
      holding_days: holding,
      size_value: sizeValue,
      max_switches: maxSwitches,
      initial_cash: initialCash,
    }),
    onSuccess: () => refetchAccounts(),
  })

  const stop = useMutation({
    mutationFn: (account: string) => api.factorRankLiveStop(account),
    onSuccess: () => refetchAccounts(),
  })

  const { data: accountsData, refetch: refetchAccounts } = useQuery({
    queryKey: ['factor-rank-live-accounts'],
    queryFn: api.factorRankLiveAccounts,
    staleTime: 30 * 1000,
  })

  const replayData = replay.data
  const accounts = accountsData?.accounts ?? []

  return (
    <div className="rounded-lg border border-border bg-base p-4">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <div className="text-xs text-secondary">
          实盘拟合（多头 top N · 真实口径）
          <span className="ml-2 text-[10px] text-muted">佣金万2.5 / 印花税千1(卖) / 滑点5bps · T+1开盘成交 · 一字涨跌停不可成交</span>
        </div>
      </div>

      {/* 参数区 */}
      <div className="mt-3 flex flex-wrap items-center gap-3 text-xs">
        <div className="flex items-center gap-1.5">
          <span className="text-muted">持仓</span>
          <select value={topN} onChange={e => setTopN(Number(e.target.value))} className="rounded-md border border-border bg-base px-2 py-1 text-foreground">
            {[5, 10, 15, 20].map(n => <option key={n} value={n}>{n} 只</option>)}
          </select>
        </div>
        <div className="flex items-center gap-1.5">
          <span className="text-muted">回看</span>
          <select value={days} onChange={e => setDays(Number(e.target.value))} className="rounded-md border border-border bg-base px-2 py-1 text-foreground">
            {[120, 250, 500].map(n => <option key={n} value={n}>{n} 交易日</option>)}
          </select>
        </div>
        <div className="flex items-center gap-1.5">
          <span className="text-muted">本金</span>
          <select value={initialCash} onChange={e => setInitialCash(Number(e.target.value))} className="rounded-md border border-border bg-base px-2 py-1 text-foreground">
            {[{ v: 5_000, l: '5千' }, { v: 10_000, l: '1万' }, { v: 50_000, l: '5万' }, { v: 500_000, l: '50万' }, { v: 1_000_000, l: '100万' }, { v: 2_000_000, l: '200万' }].map(o => <option key={o.v} value={o.v}>{o.l}</option>)}
          </select>
        </div>

        <button
          onClick={() => replay.mutate()}
          disabled={replay.isPending}
          className="ml-auto flex items-center gap-1.5 rounded-md bg-primary px-3 py-1.5 font-medium text-primary-foreground disabled:opacity-60"
        >
          <Play className="h-3.5 w-3.5" />
          {replay.isPending ? '回放中…' : '历史回放拟合'}
        </button>
      </div>

      {replay.isError && (
        <div className="mt-3 rounded-md bg-red-500/10 px-3 py-2 text-xs text-red-500">回放失败：{String(replay.error)}</div>
      )}

      {/* 回放结果：多时间线对比 */}
      {replayData && replayData.results.length > 0 && (
        <div className="mt-4">
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <div className="text-[11px] text-muted">
              归一化净值对比（起点=1，共 {replayData.results[0].metrics.days} 交易日，top {replayData.top_n}）
            </div>
            <div className="flex items-center gap-0.5 rounded-md border border-border p-0.5">
              <button
                onClick={() => setHedgeMode('long')}
                className={cn('rounded px-2 py-0.5 text-[11px]', hedgeMode === 'long' ? 'bg-primary text-primary-foreground' : 'text-muted hover:text-foreground')}
              >
                纯多头
              </button>
              <button
                onClick={() => setHedgeMode('short')}
                className={cn('rounded px-2 py-0.5 text-[11px]', hedgeMode === 'short' ? 'bg-primary text-primary-foreground' : 'text-muted hover:text-foreground')}
              >
                空头(理论)
              </button>
              <button
                onClick={() => setHedgeMode('hedged')}
                className={cn('rounded px-2 py-0.5 text-[11px]', hedgeMode === 'hedged' ? 'bg-primary text-primary-foreground' : 'text-muted hover:text-foreground')}
              >
                中性(等权代理)
              </button>
              <button
                onClick={() => setHedgeMode('hedged_ic')}
                disabled={!replayData.results[0]?.hedged_ic}
                className={cn('rounded px-2 py-0.5 text-[11px]', hedgeMode === 'hedged_ic' ? 'bg-primary text-primary-foreground' : 'text-muted hover:text-foreground', !replayData.results[0]?.hedged_ic && 'opacity-40')}
              >
                中性(IC)
              </button>
              <button
                onClick={() => setHedgeMode('hedged_im')}
                disabled={!replayData.results[0]?.hedged_im}
                className={cn('rounded px-2 py-0.5 text-[11px]', hedgeMode === 'hedged_im' ? 'bg-primary text-primary-foreground' : 'text-muted hover:text-foreground', !replayData.results[0]?.hedged_im && 'opacity-40')}
              >
                中性(IM)
              </button>
            </div>
          </div>
          <LiveChart results={replayData.results} mode={hedgeMode} />

          <div className="mt-3 overflow-x-auto">
            <table className="w-full text-[11px]">
              <thead>
                <tr className="border-b border-border text-left text-[10px] text-muted">
                  <th className="px-2 py-1.5 font-normal">时间线</th>
                  <th className="px-2 py-1.5 text-right font-normal">累计收益</th>
                  <th className="px-2 py-1.5 text-right font-normal">年化</th>
                  <th className="px-2 py-1.5 text-right font-normal">夏普</th>
                  <th className="px-2 py-1.5 text-right font-normal">最大回撤</th>
                  <th className="px-2 py-1.5 text-right font-normal">胜率</th>
                  {hedgeMode === 'long' && (
                    <>
                      <th className="px-2 py-1.5 text-right font-normal">年换手</th>
                      <th className="px-2 py-1.5 text-right font-normal">交易数</th>
                    </>
                  )}
                </tr>
              </thead>
              <tbody>
                {replayData.results.map(r => {
                  const hd = hedgeMode === 'long' ? null : hedgeOf(r, hedgeMode)
                  const mm = hd ? hd.metrics : r.metrics
                  return (
                    <tr key={r.label} className="border-b border-border/50">
                      <td className="px-2 py-1.5 text-secondary">{r.label}</td>
                      <td className={cn('px-2 py-1.5 text-right font-mono', pctColor(mm.total_return))}>{fmtPct(mm.total_return * 100)}</td>
                      <td className={cn('px-2 py-1.5 text-right font-mono', pctColor(mm.annual_return))}>{fmtPct(mm.annual_return * 100)}</td>
                      <td className={cn('px-2 py-1.5 text-right font-mono', scoreColor(mm.sharpe))}>{mm.sharpe.toFixed(2)}</td>
                      <td className="px-2 py-1.5 text-right font-mono text-red-500">{fmtPct(mm.max_drawdown * 100)}</td>
                      <td className="px-2 py-1.5 text-right font-mono text-secondary">{fmtPct(mm.win_rate * 100, 1)}</td>
                      {hedgeMode === 'long' && (
                        <>
                          <td className="px-2 py-1.5 text-right font-mono text-secondary">{r.metrics.turnover_annual.toFixed(1)}x</td>
                          <td className="px-2 py-1.5 text-right font-mono text-secondary">{r.trade_count}</td>
                        </>
                      )}
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
          {hedgeMode === 'short' && (
            <p className="mt-2 text-[10px] text-muted">
              纯空头口径：做空综合分最低的 bottom N，空头日收益 = −(bottom N 等权日收益)。融券理论口径（A 股券源稀缺、成本高），不模拟融券成交与涨跌停、不计费用，仅用于观察「做空最差标的」是否贡献 alpha。
            </p>
          )}
          {hedgeMode === 'hedged' && (
            <p className="mt-2 text-[10px] text-muted">
              市场中性口径：对冲后日收益 = 纯多头日收益 − 全市场等权日收益（beta 代理，非真实股指期货）。净值 &gt;1.0 表示有正超额 alpha。
            </p>
          )}
          {hedgeMode === 'hedged_ic' && (
            <p className="mt-2 text-[10px] text-muted">
              IC 对冲：做空中证500(000905)，对冲后日收益 = 多头 − 中证500收益 − 年化贴水(10% 假设摊销)。贴水为经验值，实际需查实时基差；保证金/展期摩擦未计入。
            </p>
          )}
          {hedgeMode === 'hedged_im' && (
            <p className="mt-2 text-[10px] text-muted">
              IM 对冲：做空中证1000(000852)，对冲后日收益 = 多头 − 中证1000收益 − 年化贴水(12% 假设摊销)。贴水为经验值，实际需查实时基差；保证金/展期摩擦未计入。
            </p>
          )}
          {/* 买卖成交记录明细 */}
          {replayData.results.length > 0 && (
            <div className="mt-4 border-t border-border/50 pt-3">
              <div className="mb-2 flex flex-wrap items-center gap-2 text-xs">
                <span className="text-secondary">买卖成交记录</span>
                <select
                  value={tradeTimeline}
                  onChange={e => setTradeTimeline(Number(e.target.value))}
                  className="rounded-md border border-border bg-base px-2 py-1 text-foreground"
                >
                  {replayData.results.map((r, i) => (
                    <option key={r.label} value={i}>{r.label}</option>
                  ))}
                </select>
                <span className="text-[10px] text-muted">共 {replayData.results[tradeTimeline]?.trades.length ?? 0} 笔</span>
              </div>
              <div className="max-h-64 overflow-y-auto">
                <table className="w-full text-[11px]">
                  <thead>
                    <tr className="sticky top-0 border-b border-border bg-base text-left text-[10px] text-muted">
                      <th className="px-2 py-1.5 font-normal">日期</th>
                      <th className="px-2 py-1.5 font-normal">方向</th>
                      <th className="px-2 py-1.5 font-normal">代码</th>
                      <th className="px-2 py-1.5 font-normal">名称</th>
                      <th className="px-2 py-1.5 text-right font-normal">数量(股)</th>
                      <th className="px-2 py-1.5 text-right font-normal">成交价</th>
                      <th className="px-2 py-1.5 text-right font-normal">成交额</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(replayData.results[tradeTimeline]?.trades ?? []).slice(0, 200).map((t, i) => (
                      <tr key={`${t.date}-${t.symbol}-${t.side}-${i}`} className="border-b border-border/50">
                        <td className="px-2 py-1.5 font-mono text-secondary">{t.date}</td>
                        <td className={cn('px-2 py-1.5 font-medium', t.side === 'buy' ? 'text-red-500' : 'text-emerald-500')}>
                          {t.side === 'buy' ? '买入' : '卖出'}
                        </td>
                        <td className="px-2 py-1.5 font-mono">{t.symbol}</td>
                        <td className="px-2 py-1.5">{t.name}</td>
                        <td className="px-2 py-1.5 text-right font-mono">{t.qty.toLocaleString()}</td>
                        <td className="px-2 py-1.5 text-right font-mono">{t.price.toFixed(2)}</td>
                        <td className="px-2 py-1.5 text-right font-mono">{t.amount.toLocaleString()}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {(replayData.results[tradeTimeline]?.trades.length ?? 0) > 200 && (
                <p className="mt-1 text-[10px] text-muted">仅展示前 200 笔，共 {replayData.results[tradeTimeline].trades.length} 笔</p>
              )}
            </div>
          )}
          <p className="mt-2 text-[10px] text-muted">{replayData.note}</p>
        </div>
      )}

      {/* 向前模拟盘启动区 */}
      <div className="mt-4 border-t border-border/50 pt-3">
        <div className="mb-2 text-xs text-secondary">向前实时模拟盘（落地虚拟账户 · 每日自动调仓）</div>
        <div className="mb-2 text-[10px] text-muted">多账户独立运行：每次点「启动模拟盘」都新建一个独立虚拟账户（ID 自动生成），本金/单只金额各自独立。小本金（如 5 千）建议「持仓」选 3–5 只、「单只金额」≤ 1000 元——A 股一手 = 100 股，单只金额太低时高价股会因「金额不足一手」被拒。</div>
        <div className="flex flex-wrap items-center gap-3 text-xs">
          <div className="flex items-center gap-1.5">
            <span className="text-muted">调仓周期</span>
            <select value={rebalance} onChange={e => setRebalance(Number(e.target.value))} className="rounded-md border border-border bg-base px-2 py-1 text-foreground">
              {[{ v: 1, l: '日频' }, { v: 5, l: '周频' }, { v: 10, l: '双周' }, { v: 21, l: '月频' }].map(o => <option key={o.v} value={o.v}>{o.l}</option>)}
            </select>
          </div>
          <div className="flex items-center gap-1.5">
            <span className="text-muted">持有期</span>
            <select value={holding} onChange={e => setHolding(Number(e.target.value))} className="rounded-md border border-border bg-base px-2 py-1 text-foreground">
              {[{ v: 0, l: '换仓制' }, { v: 3, l: '3日' }, { v: 5, l: '5日' }, { v: 10, l: '10日' }].map(o => <option key={o.v} value={o.v}>{o.l}</option>)}
            </select>
          </div>
          <div className="flex items-center gap-1.5">
            <span className="text-muted">单只金额</span>
            <select value={sizeValue} onChange={e => setSizeValue(Number(e.target.value))} className="rounded-md border border-border bg-base px-2 py-1 text-foreground">
              {[{ v: 500, l: '500元' }, { v: 1_000, l: '1000元' }, { v: 2_000, l: '2000元' }, { v: 5_000, l: '5000元' }, { v: 20_000, l: '2万' }, { v: 50_000, l: '5万' }, { v: 100_000, l: '10万' }].map(o => <option key={o.v} value={o.v}>{o.l}</option>)}
            </select>
          </div>
          <div className="flex items-center gap-1.5">
            <span className="text-muted">单次换仓</span>
            <select value={maxSwitches} onChange={e => setMaxSwitches(Number(e.target.value))} className="rounded-md border border-border bg-base px-2 py-1 text-foreground">
              {[{ v: 1, l: '最多1只' }, { v: 2, l: '最多2只' }, { v: 3, l: '最多3只' }, { v: 0, l: '不限' }].map(o => <option key={o.v} value={o.v}>{o.l}</option>)}
            </select>
          </div>
          <button
            onClick={() => start.mutate()}
            disabled={start.isPending}
            className="ml-auto flex items-center gap-1.5 rounded-md border border-primary px-3 py-1.5 font-medium text-primary disabled:opacity-60"
          >
            <Rocket className="h-3.5 w-3.5" />
            {start.isPending ? '启动中…' : '启动模拟盘'}
          </button>
        </div>

        {start.isError && (
          <div className="mt-2 rounded-md bg-red-500/10 px-3 py-2 text-xs text-red-500">启动失败：{String(start.error)}</div>
        )}
        {start.isSuccess && start.data && (
          <div className="mt-2 rounded-md bg-emerald-500/10 px-3 py-2 text-xs text-emerald-500">
            已启动账户 <span className="font-mono">{start.data.account}</span>（{start.data.name}），首次调仓目标 {start.data.target.length} 只：
            卖 {start.data.sells} · 买 {start.data.buys}
            {start.data.errors.length > 0 && <span className="ml-1 text-red-400">（{start.data.errors.length} 笔被拒：{start.data.errors[0]}）</span>}
          </div>
        )}

        {accounts.length > 0 && (
          <div className="mt-3 overflow-x-auto">
            <table className="w-full text-[11px]">
              <thead>
                <tr className="border-b border-border text-left text-[10px] text-muted">
                  <th className="px-2 py-1.5 font-normal">账户</th>
                  <th className="px-2 py-1.5 font-normal">方案</th>
                  <th className="px-2 py-1.5 text-right font-normal">目标持仓</th>
                  <th className="px-2 py-1.5 text-right font-normal">调仓周期</th>
                  <th className="px-2 py-1.5 text-right font-normal">上次调仓</th>
                  <th className="px-2 py-1.5 text-right font-normal">状态</th>
                  <th className="px-2 py-1.5 text-right font-normal"></th>
                </tr>
              </thead>
              <tbody>
                {accounts.map(a => (
                  <tr
                    key={a.account}
                    onClick={() => setLiveAccount(prev => prev === a.account ? null : a.account)}
                    className={cn('cursor-pointer border-b border-border/50', liveAccount === a.account && 'bg-primary/5')}
                  >
                    <td className="px-2 py-1.5 font-mono text-secondary">{a.account}</td>
                    <td className="px-2 py-1.5">{a.preset ?? '—'}</td>
                    <td className="px-2 py-1.5 text-right font-mono">{a.top_n}</td>
                    <td className="px-2 py-1.5 text-right">{a.rebalance_days} 日</td>
                    <td className="px-2 py-1.5 text-right text-muted">{a.last_rebalance_date ?? '—'}</td>
                    <td className={cn('px-2 py-1.5 text-right', a.enabled ? 'text-emerald-500' : 'text-muted')}>
                      {a.enabled ? '运行中' : '已停止'}
                    </td>
                    <td className="px-2 py-1.5 whitespace-nowrap text-right">
                      <button
                        onClick={e => { e.stopPropagation(); setLiveAccount(prev => prev === a.account ? null : a.account) }}
                        className="text-[10px] text-primary hover:text-primary/80"
                      >
                        {liveAccount === a.account ? '收起' : '明细'}
                      </button>
                      {a.enabled && (
                        <button
                          onClick={e => { e.stopPropagation(); stop.mutate(a.account) }}
                          disabled={stop.isPending}
                          className="ml-2 text-[10px] text-muted hover:text-red-500"
                        >
                          停止
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {liveAccount && accounts.some(a => a.account === liveAccount) && (
          <LiveAccountDetail account={liveAccount} />
        )}
      </div>
    </div>
  )
}

export function FactorRank() {
  const [industry, setIndustry] = useState<string>('')
  const [concept, setConcept] = useState<string>('')
  const [conceptQuery, setConceptQuery] = useState<string>('')
  const [conceptOpen, setConceptOpen] = useState(false)
  const [limit, setLimit] = useState(100)
  const [preset, setPreset] = useState<string>('')
  const [perfMode, setPerfMode] = useState<'long' | 'short' | 'ls'>('long')
  const [previewSymbol, setPreviewSymbol] = useState<string | null>(null)
  const [previewName, setPreviewName] = useState<string>('')

  const { data: industriesData } = useQuery({
    queryKey: ['factor-rank-industries'],
    queryFn: api.factorRankIndustries,
  })

  const { data: conceptsData } = useQuery({
    queryKey: ['factor-rank-concepts'],
    queryFn: api.factorRankConcepts,
    staleTime: 10 * 60 * 1000,
  })

  const { data: presetsData } = useQuery({
    queryKey: ['factor-rank-presets'],
    queryFn: api.factorRankPresets,
  })

  const { data, isLoading, isFetching, refetch } = useQuery({
    queryKey: ['factor-rank', industry, concept, limit, preset],
    queryFn: () => api.factorRank(industry || undefined, concept || undefined, limit, preset || undefined),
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
  const concepts = useMemo(() => {
    const all = conceptsData?.concepts ?? []
    const q = conceptQuery.trim()
    if (!q) return all
    return all.filter(c => c.includes(q))
  }, [conceptsData, conceptQuery])
  const rows = data?.rows ?? []
  const m = perf?.metrics
  const perfLeg = perfMode === 'long' ? perf?.long : perfMode === 'short' ? perf?.short : null
  const perfMetrics = perfLeg ? perfLeg.metrics : perf?.metrics
  const perfNav = perfLeg ? perfLeg.nav : perf?.nav

  return (
    <div className="flex min-h-full flex-col gap-4 p-4 md:p-6">
      <PageHeader
        title="量化投研排名"
        subtitle="多因子综合评分 · 14 风格因子加权（8 个可回测量价/财务风格 + 舆情/预期/资金/事件/筹码/红利 6 个快照风格）"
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
          <div className="flex flex-col gap-2">
            {/* 多空口径切换 */}
            <div className="flex rounded-md border border-border bg-base p-0.5 text-[11px]">
              {([
                ['long', '纯多头'],
                ['short', '空头(理论)'],
                ['ls', '多空价差'],
              ] as const).map(([k, label]) => (
                <button
                  key={k}
                  onClick={() => setPerfMode(k)}
                  className={cn(
                    'flex-1 rounded px-1 py-0.5 text-center transition-colors',
                    perfMode === k ? 'bg-primary text-primary-foreground' : 'text-muted hover:text-foreground',
                  )}
                >
                  {label}
                </button>
              ))}
            </div>
            <div className="grid grid-cols-2 gap-2">
              {perfMetrics ? [
                { label: perfMode === 'ls' ? 'Alpha(年化超额)' : '年化超额(对基准)', value: fmtPct(perfMetrics.alpha_annual * 100), color: pctColor(perfMetrics.alpha_annual) },
                { label: 'Beta(市场敞口)', value: perfMetrics.beta.toFixed(2), color: 'text-foreground' },
                { label: 'Sharpe(夏普)', value: perfMetrics.sharpe.toFixed(2), color: scoreColor(perfMetrics.sharpe) },
                { label: '年化收益', value: fmtPct(perfMetrics.annual_return * 100), color: pctColor(perfMetrics.annual_return) },
                { label: '累计收益', value: fmtPct(perfMetrics.total_return * 100), color: pctColor(perfMetrics.total_return) },
                { label: '最大回撤', value: fmtPct(perfMetrics.max_drawdown * 100), color: pctColor(perfMetrics.max_drawdown) },
              ].map(c => (
                <div key={c.label} className="rounded-lg border border-border bg-base p-3">
                  <div className="text-[10px] text-muted">{c.label}</div>
                  <div className={cn('mt-1 font-mono text-base font-medium', c.color)}>{c.value}</div>
                </div>
              )) : null}
            </div>
          </div>
          {/* 净值曲线 */}
          <div className="rounded-lg border border-border bg-base p-3">
            <div className="mb-2 text-xs text-secondary">
              {perfMode === 'long' && `纯多头净值（做多 top 10%，T日选股 T+1持有，近 ${m.days} 交易日）`}
              {perfMode === 'short' && `纯空头净值（做空 bottom 10%，融券理论口径，近 ${m.days} 交易日）`}
              {perfMode === 'ls' && `多空价差净值（做多 top 10% − 做空 bottom 10%，近 ${m.days} 交易日）`}
            </div>
            <NavChart
              nav={perfNav ?? []}
              benchmark={perf?.benchmark ?? []}
              name={perfMode === 'long' ? '纯多头' : perfMode === 'short' ? '纯空头' : '多空价差'}
            />
          </div>
        </div>
      )}

      {/* 权重说明 */}
      {perf?.weights && (
        <div className="flex flex-wrap items-center gap-2 rounded-lg border border-border bg-base px-3 py-2 text-[11px] text-muted">
          <span className="text-secondary">风格权重</span>
          {Object.entries(perf.weights).map(([k, v]) => (
            <span
              key={k}
              className={cn(
                'rounded px-1.5 py-0.5',
                v > 0 ? 'bg-secondary/5' : 'opacity-40 line-through',
              )}
              title={v > 0 ? `${k} 权重 ${(v * 100).toFixed(0)}%` : `${k} 已停用（噪声因子）`}
            >
              {k} {(v * 100).toFixed(0)}%
            </span>
          ))}
        </div>
      )}

      {/* 因子稳定性诊断 */}
      <StabilityPanel data={icRolling} loading={icRollingLoading} />

      {/* 宏观流动性看板 */}
      <MacroPanel />

      {/* 黄金/避险看板 */}
      <GoldPanel />

      {/* 实盘拟合：历史回放 + 向前模拟盘 */}
      <LiveFitPanel preset={preset} />

      {/* 筛选条 */}
      <div className="flex flex-wrap items-center gap-3">
        <div className="flex items-center gap-2">
          <span className="text-xs text-muted">权重</span>
          <select
            value={preset}
            onChange={e => setPreset(e.target.value)}
            className="rounded-md border border-border bg-base px-2 py-1.5 text-xs text-foreground"
          >
            <option value="">默认(去噪)</option>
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
        <div className="relative flex items-center gap-2">
          <span className="text-xs text-muted">概念</span>
          <button
            onClick={() => setConceptOpen(o => !o)}
            className="flex min-w-[120px] items-center justify-between gap-1 rounded-md border border-border bg-base px-2 py-1.5 text-xs text-foreground"
          >
            <span className={concept ? 'text-foreground' : 'text-muted'}>{concept || '全部概念'}</span>
            <span className="text-[10px] text-muted">{conceptOpen ? '▲' : '▼'}</span>
          </button>
          {conceptOpen && (
            <div className="absolute left-[44px] top-full z-20 mt-1 w-60 overflow-hidden rounded-md border border-border bg-base shadow-lg">
              <div className="border-b border-border p-1.5">
                <input
                  autoFocus
                  value={conceptQuery}
                  onChange={e => setConceptQuery(e.target.value)}
                  placeholder="搜索概念（如 算力 / 人工智能 / 半导体）"
                  className="w-full rounded border border-border bg-base px-2 py-1 text-xs text-foreground placeholder:text-muted focus:outline-none"
                />
              </div>
              <div className="max-h-56 overflow-y-auto">
                <button
                  onClick={() => { setConcept(''); setConceptQuery(''); setConceptOpen(false) }}
                  className={cn('block w-full px-3 py-1.5 text-left text-xs hover:bg-secondary/5', !concept ? 'text-primary' : 'text-secondary')}
                >
                  全部概念
                </button>
                {concepts.map(c => (
                  <button
                    key={c}
                    onClick={() => { setConcept(c); setConceptQuery(''); setConceptOpen(false) }}
                    className={cn('block w-full px-3 py-1.5 text-left text-xs hover:bg-secondary/5', concept === c ? 'text-primary' : 'text-secondary')}
                  >
                    {c}
                  </button>
                ))}
                {concepts.length === 0 && (
                  <div className="px-3 py-2 text-xs text-muted">无匹配概念</div>
                )}
              </div>
            </div>
          )}
        </div>
        <div className="flex items-center gap-2">
          <span className="text-xs text-muted">Top</span>
          <select
            value={limit}
            onChange={e => setLimit(Number(e.target.value))}
            className="rounded-md border border-border bg-base px-2 py-1.5 text-xs text-foreground"
          >
            {[50, 100, 200, 300, 500, 1000].map(n => (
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
            {concept ? `「${concept}」暂无数据` : industry ? `「${industry}」暂无数据` : '暂无数据'}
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
                    {fmtPct(row.change_pct == null ? null : row.change_pct * 100)}
                  </td>
                  {STYLE_LABELS.map(g => (
                    <td key={g.key} className={cn('px-3 py-1.5 text-right font-mono', scoreColor(row[g.key]))}>
                      {fmtScore(row[g.key])}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      <p className="text-[10px] text-muted">
        综合得分 = 风格因子加权（默认「去噪」方案：仅交易活跃度/动量/低波动有稳定正信号，其余量价/财务噪声因子权重归零；舆情/预期/资金/事件/筹码/红利 6 个快照因子为观察仓小权重，见上方「风格权重」或切换预设），风格内因子等权、截面 z 分标准化。快照因子（舆情/预期/资金/事件/筹码/红利）仅当日截面、覆盖率有限、缺失填中性。点击任意一行可查看个股日K与成交详情。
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
