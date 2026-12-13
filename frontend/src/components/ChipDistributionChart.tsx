import { useEffect, useMemo, useRef } from 'react'
import { useQuery } from '@tanstack/react-query'
import * as echarts from 'echarts'
import type { ECharts, EChartsOption } from 'echarts'
import { api, type KlineCyqResponse } from '@/lib/api'
import { chartTheme, useTheme } from '@/lib/theme'
import { fmtPct } from '@/lib/format'

// 序列色 (双主题通用) — 与 K 线涨跌色一致: 获利盘=红, 套牢盘=绿。
const BULL = '#C74040'
const BEAR = '#2D9B65'
const AVG_COST_COLOR = '#FACC15'

interface Props {
  symbol: string
  height?: number
}

/** 计算等间距价格桶边界 [price_low .. price_high], 与后端 linspace 口径一致。 */
function bucketEdges(d: KlineCyqResponse): number[] {
  const n = d.buckets
  const step = (d.price_high - d.price_low) / n
  const edges: number[] = []
  for (let i = 0; i <= n; i++) edges.push(d.price_low + step * i)
  return edges
}

function fmtPrice(v: number): string {
  if (v >= 1000) return v.toFixed(1)
  if (v >= 100) return v.toFixed(2)
  return v.toFixed(2)
}

function buildOption(d: KlineCyqResponse, theme: ReturnType<typeof chartTheme>): EChartsOption {
  const ct = theme
  const edges = bucketEdges(d)
  const last = d.last_price ?? d.avg_cost

  // 每桶数据: value=[ratio, 桶下界, 桶上界], 获利(≤现价)红 / 套牢(>现价)绿
  const barData = d.ratios.map((ratio, i) => {
    const profit = d.prices[i] <= last
    return {
      value: [ratio, edges[i], edges[i + 1]],
      itemStyle: { color: profit ? BULL : BEAR, opacity: 0.85 },
    }
  })

  // 现价 / 平均成本 / 70% / 90% 成本区间的参考线
  const markLines = [
    {
      yAxis: last,
      name: '现价',
      lineStyle: { color: ct.textStrong, width: 1.4, type: 'solid' as const },
      label: {
        show: true,
        position: 'insideEndTop' as const,
        color: ct.textStrong,
        fontSize: 10,
        fontFamily: 'JetBrains Mono, monospace',
        formatter: `现价 ${fmtPrice(last)}`,
      },
    },
    {
      yAxis: d.avg_cost,
      name: '平均成本',
      lineStyle: { color: AVG_COST_COLOR, width: 1, type: 'dashed' as const },
      label: {
        show: true,
        position: 'insideEndBottom' as const,
        color: AVG_COST_COLOR,
        fontSize: 9,
        fontFamily: 'JetBrains Mono, monospace',
        formatter: `成本 ${fmtPrice(d.avg_cost)}`,
      },
    },
    {
      yAxis: d.cost_90[0],
      name: '90%下',
      lineStyle: { color: ct.text, width: 0.8, type: 'dotted' as const },
      label: { show: false },
    },
    {
      yAxis: d.cost_90[1],
      name: '90%上',
      lineStyle: { color: ct.text, width: 0.8, type: 'dotted' as const },
      label: { show: false },
    },
  ]

  const markAreas = [
    [
      { yAxis: d.cost_70[0], itemStyle: { color: ct.fillSubtle } },
      { yAxis: d.cost_70[1] },
    ],
    [
      { yAxis: d.cost_90[0], itemStyle: { color: ct.fillSubtle } },
      { yAxis: d.cost_90[1] },
    ],
  ]

  return {
    animation: false,
    grid: { left: 8, right: 60, top: 10, bottom: 24, containLabel: false },
    xAxis: {
      type: 'value',
      axisLine: { show: false },
      axisTick: { show: false },
      splitLine: { lineStyle: { color: ct.grid } },
      axisLabel: {
        color: ct.text,
        fontSize: 9,
        fontFamily: 'JetBrains Mono, monospace',
        formatter: (v: number) => `${(v * 100).toFixed(0)}%`,
      },
    },
    yAxis: {
      type: 'value',
      min: d.price_low,
      max: d.price_high,
      axisLine: { lineStyle: { color: ct.border } },
      axisLabel: {
        color: ct.text,
        fontSize: 10,
        fontFamily: 'JetBrains Mono, monospace',
        formatter: (v: number) => fmtPrice(v),
      },
      splitLine: { lineStyle: { color: ct.grid } },
    },
    tooltip: {
      trigger: 'item',
      backgroundColor: ct.tooltipBg,
      borderColor: ct.tooltipBorder,
      textStyle: { color: ct.tooltipText, fontSize: 11 },
      formatter: (params: any) => {
        const v = params.value as number[]
        if (!v || v.length < 3) return ''
        return `价格 ${fmtPrice(v[1])} ~ ${fmtPrice(v[2])}<br/>筹码占比 ${(v[0] * 100).toFixed(2)}%`
      },
    },
    series: [
      {
        type: 'custom',
        coordinateSystem: 'cartesian2d',
        renderItem: (_params: any, api: any) => {
          const ratio = api.value(0) as number
          const pLo = api.value(1) as number
          const pHi = api.value(2) as number
          const start = api.coord([0, pLo])
          const end = api.coord([ratio, pHi])
          return {
            type: 'rect',
            shape: {
              x: start[0],
              y: end[1],
              width: end[0] - start[0],
              height: start[1] - end[1],
            },
            style: api.style(),
          }
        },
        data: barData,
        silent: false,
      },
      {
        type: 'scatter',
        data: [],
        markLine: { symbol: 'none', data: markLines },
        markArea: { silent: true, data: markAreas as any },
        tooltip: { show: false },
      },
    ],
  }
}

export function ChipDistributionChart({ symbol, height = 420 }: Props) {
  const theme = useTheme()
  const ct = useMemo(() => chartTheme(theme), [theme])
  const containerRef = useRef<HTMLDivElement>(null)
  const chartRef = useRef<ECharts | null>(null)

  const cyq = useQuery({
    queryKey: ['kline-cyq', symbol],
    queryFn: () => api.klineCyq(symbol),
    staleTime: 30_000,
    refetchInterval: 60_000,
    retry: 1,
  })

  // 初始化 chart (仅一次)
  useEffect(() => {
    const el = containerRef.current
    if (!el) return
    const chart = echarts.init(el, undefined, { renderer: 'canvas' })
    chartRef.current = chart
    const ro = new ResizeObserver(() => chart.resize())
    ro.observe(el)
    return () => {
      ro.disconnect()
      chart.dispose()
      chartRef.current = null
    }
  }, [])

  // 数据 / 主题变更时全量重建
  useEffect(() => {
    const chart = chartRef.current
    const d = cyq.data
    if (!chart || !d) return
    chart.setOption(buildOption(d, ct), true)
  }, [cyq.data, ct])

  const d = cyq.data

  if (cyq.isLoading) {
    return <div className="flex h-64 items-center justify-center text-xs text-muted">筹码分布计算中…</div>
  }
  if (cyq.isError || !d) {
    return (
      <div className="flex h-64 flex-col items-center justify-center gap-1 text-xs text-muted">
        <span>筹码分布不可用</span>
        <span className="text-[11px] text-muted/70">
          {cyq.isError ? '仅支持已同步流通股本与日K的股票标的' : '无数据'}
        </span>
      </div>
    )
  }

  const profitPct = d.profit_ratio * 100
  const band = (b: [number, number]) => `${fmtPrice(b[0])} ~ ${fmtPrice(b[1])}`

  return (
    <div className="flex min-w-0 flex-col gap-3">
      {/* 统计信息条 */}
      <div className="grid grid-cols-2 gap-x-4 gap-y-2 sm:grid-cols-3">
        <Stat label="获利比例" value={fmtPct(d.profit_ratio)} valueCls={profitPct >= 50 ? 'text-bull' : 'text-bear'} />
        <Stat label="平均成本" value={fmtPrice(d.avg_cost)} />
        <Stat label="70% 成本区间" value={band(d.cost_70)} />
        <Stat label="90% 成本区间" value={band(d.cost_90)} />
        <Stat label="筹码集中度" value={d.concentration.toFixed(4)} hint="越小越集中" />
        <Stat label="统计周期" value={`${d.lookback_days} 交易日`} />
      </div>

      {/* 筹码峰画布 */}
      <div
        ref={containerRef}
        style={{ height }}
        className="w-full rounded-md border border-border/60 bg-base/40"
      />

      {/* 图例 + 数据截止 */}
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[10px] text-muted">
        <Legend color={BULL} label="获利盘 (成本 < 现价)" />
        <Legend color={BEAR} label="套牢盘 (成本 > 现价)" />
        <span className="font-mono">数据截止 {d.as_of}</span>
      </div>
    </div>
  )
}

function Stat({ label, value, valueCls, hint }: { label: string; value: string; valueCls?: string; hint?: string }) {
  return (
    <div className="flex flex-col gap-0.5">
      <span className="text-[10px] text-muted">{label}{hint ? ` · ${hint}` : ''}</span>
      <span className={`font-mono text-xs font-medium ${valueCls ?? 'text-foreground'}`}>{value}</span>
    </div>
  )
}

function Legend({ color, label }: { color: string; label: string }) {
  return (
    <span className="inline-flex items-center gap-1.5">
      <span className="h-2 w-2 rounded-sm" style={{ backgroundColor: color }} />
      {label}
    </span>
  )
}
