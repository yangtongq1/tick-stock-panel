/**
 * 看板展示组件 — 从 pages/Dashboard.tsx 原样搬移, 行为与视觉不变。
 *
 * 组件均为"props 进, 展示出"的纯展示件; 数据切片与交互回调由 Dashboard 页
 * 提供(overview 主查询仍集中在页面层, 避免 widget 各自重复请求)。
 */
import { Link, useNavigate } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { motion } from 'framer-motion'
import { ArrowDownRight, ArrowUpRight, Flame } from 'lucide-react'
import { api, type MarketSnapshotRow, type OverviewDimensionRankItem, type OverviewMarket, type AlertEvent } from '@/lib/api'
import { fmtBigNum, fmtPct } from '@/lib/format'
import { dimensionKindForSourceField, type DimensionMembersTarget } from '@/components/DimensionMembersDialog'
import { cn } from '@/lib/cn'
import { cnSignal } from '@/lib/signals'
import { useCustomSignalNames } from '@/lib/useCustomSignalNames'
import { strategyEventMeta, strategyName } from '@/lib/strategyMonitorEvents'
import { boardTag } from '@/components/stock-table/primitives'
import { toNavItems, type NavItem } from '@/lib/listNav'
import { fmtPrice, fmtIndexPct, fmtStockPct, pctClass, scoreColor as scoreColorValue, SectionTitle, MiniMetric } from './shared'

// 切股导航列表构建 (与列表展示行一致: StockList 只显示前 8)
export function stockListNav(rows: MarketSnapshotRow[]): NavItem[] {
  return toNavItems(rows.slice(0, 8))
}
export function rankNav(rank?: OverviewMarket['concept_rank']): NavItem[] {
  const leaders = [...(rank?.leading ?? []), ...(rank?.lagging ?? [])]
    .map(r => r.leader)
    .filter((l): l is NonNullable<typeof l> & { symbol: string } => !!l?.symbol)
  return toNavItems(leaders)
}

// ===== 指数行情条 =====
export function IndexTicker({ item }: { item: OverviewMarket['indices'][number] }) {
  const pct = item.change_pct
  const isUp = (pct ?? 0) >= 0
  return (
    <Link
      to={`/indices?symbol=${encodeURIComponent(item.symbol)}`}
      className="grid min-w-0 grid-cols-[1fr_auto] items-center gap-x-2 gap-y-0.5 rounded-lg border border-border bg-elevated/45 px-1.5 py-1 shadow-[0_1px_1px_hsl(var(--border)/0.3)] backdrop-blur-sm transition-all hover:border-accent/40 hover:bg-elevated hover:shadow-[0_2px_6px_hsl(var(--accent)/0.15)]"
    >
      <div className="truncate text-xs font-medium text-foreground">{item.name || item.symbol}</div>
      <div className={`font-mono text-xs font-semibold ${pctClass(pct)}`}>{fmtIndexPct(pct)}</div>
      <div className="font-mono text-[10px] text-muted">{item.symbol}</div>
      <div className={`flex items-center gap-1 font-mono text-[11px] ${pctClass(pct)}`}>
        {isUp ? <ArrowUpRight className="h-3 w-3" /> : <ArrowDownRight className="h-3 w-3" />}
        {fmtPrice(item.last_price)}
      </div>
    </Link>
  )
}

// ===== 涨跌广度 =====
export function BreadthBar({ data }: { data: OverviewMarket['breadth'] }) {
  const denom = Math.max(data.total, 1)
  const upW = data.up / denom * 100
  const downW = data.down / denom * 100
  const flatW = Math.max(0, 100 - upW - downW)
  return (
    <div className="space-y-2">
      {/* 与上方涨跌分布同向: 左跌(绿) 右涨(红) */}
      <div className="flex h-2.5 overflow-hidden rounded-full bg-elevated">
        <div className="bg-bear/85" style={{ width: `${downW}%` }} />
        <div className="bg-muted/45" style={{ width: `${flatW}%` }} />
        <div className="bg-bull/85" style={{ width: `${upW}%` }} />
      </div>
      <div className="grid grid-cols-3 gap-1.5 text-[11px]">
        <div className="rounded bg-bear/8 px-2 py-1 text-bear">跌 <span className="font-mono">{data.down}</span></div>
        <div className="rounded bg-elevated/70 px-2 py-1 text-muted">平 <span className="font-mono">{data.flat}</span></div>
        <div className="rounded bg-bull/8 px-2 py-1 text-bull">涨 <span className="font-mono">{data.up}</span></div>
      </div>
    </div>
  )
}

// ===== 涨跌分布直方 =====
export function DistributionBars({ rows }: { rows: OverviewMarket['distribution'] }) {
  const maxCount = Math.max(...rows.map(r => r.count), 1)
  return (
    <div className="grid h-24 grid-cols-8 items-end gap-1 pt-1">
      {rows.map((r, i) => {
        const positive = i >= 4
        return (
          <div key={r.label} className="flex h-full min-w-0 flex-col items-center justify-end gap-0.5">
            <div className="font-mono text-[9px] text-muted">{r.count || ''}</div>
            <div
              className={`w-2 rounded-full ${positive ? 'bg-gradient-to-t from-bull/45 to-bull/90' : 'bg-gradient-to-t from-bear/45 to-bear/90'}`}
              style={{ height: `${Math.max(4, r.count / maxCount * 86)}%` }}
              title={`${r.label}: ${r.count}只`}
            />
            <div className="truncate text-[9px] text-muted">{r.label}</div>
          </div>
        )
      })}
    </div>
  )
}

// ===== 情绪雷达 (手写 SVG) =====
export function EmotionRadar({ radar, score }: { radar: OverviewMarket['radar']; score: number }) {
  const size = 240
  const cx = size / 2
  const cy = size / 2
  const maxR = 78
  const color = scoreColorValue(score)
  if (!radar.length) return <div className="flex h-52 items-center justify-center text-xs text-muted">暂无雷达数据</div>
  const points = radar.map((r, i) => {
    const angle = -Math.PI / 2 + i * 2 * Math.PI / radar.length
    const radius = maxR * Math.max(0, Math.min(100, r.value)) / 100
    return {
      ...r,
      x: cx + Math.cos(angle) * radius,
      y: cy + Math.sin(angle) * radius,
      lx: cx + Math.cos(angle) * (maxR + 27),
      ly: cy + Math.sin(angle) * (maxR + 27),
      gx: cx + Math.cos(angle) * maxR,
      gy: cy + Math.sin(angle) * maxR,
    }
  })
  const polygon = points.map(p => `${p.x},${p.y}`).join(' ')
  const gridPolygons = [1, 0.66, 0.33].map((level, idx) => ({
    level,
    idx,
    points: radar.map((_, i) => {
      const angle = -Math.PI / 2 + i * 2 * Math.PI / radar.length
      return `${cx + Math.cos(angle) * maxR * level},${cy + Math.sin(angle) * maxR * level}`
    }).join(' '),
  }))
  return (
    <div className="flex justify-center">
      <svg viewBox={`0 0 ${size} ${size}`} className="h-56 w-full">
        <defs>
          <radialGradient id="emotionRadarFill" cx="50%" cy="45%" r="70%">
            <stop offset="0%" stopColor={`${color}57`} />
            <stop offset="100%" stopColor={`${color}1f`} />
          </radialGradient>
          {/* 中心/网格用 CSS 变量取色, 亮暗主题自动切换 (SVG 属性支持 hsl(var(--x))) */}
          <radialGradient id="emotionRadarCenter" cx="50%" cy="50%" r="55%">
            <stop offset="0%" stopColor="hsl(var(--surface) / 0.92)" />
            <stop offset="68%" stopColor="hsl(var(--surface) / 0.70)" />
            <stop offset="100%" stopColor="hsl(var(--surface) / 0)" />
          </radialGradient>
        </defs>
        {gridPolygons.map(g => (
          <polygon
            key={g.level}
            points={g.points}
            fill={g.idx % 2 === 0 ? 'hsl(var(--elevated) / 0.55)' : 'hsl(var(--elevated) / 0.3)'}
            stroke={g.level === 1 ? 'hsl(var(--border) / 0.9)' : 'hsl(var(--border) / 0.5)'}
            strokeWidth={g.level === 1 ? 1.2 : 0.8}
          />
        ))}
        {points.map(p => <line key={p.key} x1={cx} y1={cy} x2={p.gx} y2={p.gy} stroke="hsl(var(--border) / 0.4)" />)}
        <polygon points={polygon} fill="url(#emotionRadarFill)" stroke={color} strokeWidth="2" />
        {points.map(p => <circle key={p.key} cx={p.x} cy={p.y} r="2.8" fill={color} stroke="hsl(var(--surface) / 0.9)" strokeWidth="1" />)}
        <circle cx={cx} cy={cy} r="29" fill="url(#emotionRadarCenter)" />
        <text x={cx} y={cy + 7} textAnchor="middle" className="fill-foreground font-mono text-[24px] font-bold">{score}</text>
        {points.map(p => (
          <text key={`${p.key}-label`} x={p.lx} y={p.ly + 4} textAnchor="middle" className="fill-secondary text-[10px] font-medium">{p.label}</text>
        ))}
      </svg>
    </div>
  )
}

// ===== 涨停梯队 =====
export function LadderMini({ limit }: { limit: OverviewMarket['limit'] }) {
  const tiers = limit.tiers.filter(t => t.boards >= 2).slice(0, 6)
  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between rounded bg-elevated/55 px-2 py-1.5 text-[11px]">
        <span className="text-muted">封板率</span>
        <span className="font-mono text-accent">{(limit.seal_rate ?? 0).toFixed(0)}%</span>
      </div>
      {tiers.length === 0 && <div className="rounded border border-dashed border-border py-5 text-center text-xs text-muted">暂无 2 板以上</div>}
      {tiers.map(t => {
        const stocks = t.stocks ?? []
        const shown = stocks.slice(0, 3)
        const extra = stocks.length - shown.length
        return (
          <div key={t.boards} className="rounded bg-elevated/35 px-2 py-1.5">
            <div className="grid grid-cols-[42px_1fr_auto] items-center gap-2">
              <span className={`font-mono text-sm font-bold ${t.boards >= 5 ? 'text-bull' : t.boards >= 3 ? 'text-accent' : 'text-secondary'}`}>{t.boards}板</span>
              <div className="h-1.5 overflow-hidden rounded-full bg-base">
                <div className="h-full rounded-full bg-bull/70" style={{ width: `${Math.min(100, t.count * 12)}%` }} />
              </div>
              <span className="font-mono text-xs text-foreground">{t.count}</span>
            </div>
            {stocks.length > 0 && (
              <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 pl-[50px]">
                {shown.map(s => (
                  <span key={s.symbol} className="inline-flex items-center gap-0.5 text-[9px] text-secondary">
                    {s.name || s.symbol}
                  </span>
                ))}
                {extra > 0 && (
                  <span className="inline-flex items-center text-[9px] text-muted">+{extra}</span>
                )}
              </div>
            )}
          </div>
        )
      })}
    </div>
  )
}

// ===== 四大榜单 =====
export function StockList({ title, rows, mode, onStockClick, activeSymbol }: {
  title: string; rows: MarketSnapshotRow[]; mode: 'gain' | 'loss' | 'amount' | 'active';
  onStockClick?: (symbol: string, name?: string) => void;
  activeSymbol?: string;
}) {
  return (
    <div className="flex flex-col rounded-card border border-border bg-surface/80 p-1.5 shadow-[0_1px_2px_hsl(var(--border)/0.4)] backdrop-blur-sm transition-shadow hover:shadow-[0_2px_8px_hsl(var(--border)/0.5)]">
      <div className="mb-1 flex items-center justify-between">
        <h3 className="text-xs font-semibold text-foreground">{title}</h3>
        <span className="text-[9px] text-muted">共 {rows.length} 条</span>
      </div>
      <div className="no-scrollbar flex-1 min-h-0 space-y-1 overflow-y-auto">
        {rows.map((r, idx) => (
          <div
            key={`${r.symbol}-${idx}`}
            className={`grid grid-cols-[18px_1fr_auto] items-center gap-1.5 rounded-md px-1.5 py-1 cursor-pointer transition-colors border ${r.symbol === activeSymbol ? 'bg-accent/10 border-accent/30' : 'bg-elevated/40 border-transparent hover:bg-elevated hover:brightness-110 hover:border-border/60'}`}
            onClick={() => onStockClick?.(r.symbol, r.name ?? undefined)}
          >
            <span className="text-center font-mono text-[10px] text-muted">{idx + 1}</span>
            <div className="min-w-0">
              <div className="flex items-center gap-1">
                <span className="truncate text-[11px] text-foreground">{r.name || r.symbol}</span>
                {(() => {
                  const board = boardTag(r.symbol)
                  return board ? (
                    <span className={`shrink-0 inline-flex items-center justify-center h-3 px-1 rounded text-[8px] font-bold leading-none border ${board.color}`}>
                      {board.label}
                    </span>
                  ) : null
                })()}
              </div>
              <span className="font-mono text-[9px] text-muted">{r.symbol}</span>
            </div>
            <div className="text-right">
              {mode === 'amount' ? (
                <>
                  <div className="font-mono text-[11px] text-foreground">{fmtBigNum(r.amount)}</div>
                  <div className={`font-mono text-[9px] ${pctClass(r.change_pct)}`}>{fmtStockPct(r.change_pct)}</div>
                </>
              ) : mode === 'active' ? (
                <>
                  <div className="font-mono text-[11px] text-accent">{fmtPrice(r.turnover_rate, 1)}%</div>
                  <div className={`font-mono text-[9px] ${pctClass(r.change_pct)}`}>{fmtStockPct(r.change_pct)}</div>
                </>
              ) : (
                <>
                  <div className={`font-mono text-[11px] font-semibold ${pctClass(r.change_pct)}`}>{fmtStockPct(r.change_pct)}</div>
                  <div className="font-mono text-[9px] text-muted">{fmtPrice(r.close)}</div>
                </>
              )}
            </div>
          </div>
        ))}
        {rows.length === 0 && <div className="py-5 text-center text-xs text-muted">暂无数据</div>}
      </div>
    </div>
  )
}

// ===== 概念/行业热度列 =====
export function RankColumn({ title, rows, tone, onStockClick, onDimensionClick, activeSymbol }: {
  title: string; rows: OverviewDimensionRankItem[]; tone: 'bull' | 'bear';
  onStockClick?: (symbol: string, name?: string) => void;
  onDimensionClick?: (target: DimensionMembersTarget) => void;
  activeSymbol?: string;
}) {
  return (
    <div className="no-scrollbar min-w-0 min-h-0 overflow-y-auto space-y-1">
      <div className={`text-[10px] font-medium ${tone === 'bull' ? 'text-bull' : 'text-bear'}`}>{title}</div>
      {rows.map((r, idx) => {
        const kind = r.source_field ? dimensionKindForSourceField(r.source_field) : null
        const clickable = !!(r.source_field && kind && onDimensionClick)
        const isActive = r.leader?.symbol != null && r.leader.symbol === activeSymbol
        return (
        <div
          key={`${title}-${r.name}-${idx}`}
          onClick={() => clickable && onDimensionClick!({
            kind: kind!,
            value: r.name,
            sourceField: r.source_field!,
          })}
          title={clickable ? `查看「${r.name}」成分股` : undefined}
          className={`grid grid-cols-[14px_1fr_auto] items-center gap-1 rounded-md px-1.5 py-1 border transition-colors ${
            isActive ? 'border-accent/30 bg-accent/10' : 'border-transparent bg-elevated/40'
          } ${clickable ? 'cursor-pointer hover:border-accent/40 hover:bg-elevated/70' : 'hover:border-border/60'}`}
        >
          <span className="text-center font-mono text-[9px] text-muted">{idx + 1}</span>
          <div className="min-w-0">
            <div className="truncate text-[11px] text-foreground" title={r.name}>
              {r.name}
              {clickable && <span className="ml-1 text-[8px] text-muted/50">↗</span>}
            </div>
            <div className="mt-0.5 flex items-center gap-1">
              <span className="shrink-0 font-mono text-[9px] text-muted">{r.count}只</span>
              <span className="text-muted">·</span>
              {r.leader?.symbol ? (
                <button
                  onClick={(e) => { e.stopPropagation(); onStockClick?.(r.leader!.symbol!, r.leader!.name ?? undefined) }}
                  className="truncate text-[10px] font-medium text-secondary hover:text-accent cursor-pointer transition-colors"
                  title={r.leader?.symbol ?? undefined}
                >{r.leader?.name ?? '—'}</button>
              ) : (
                <span className="truncate text-[10px] text-muted">{r.leader?.name ?? '—'}</span>
              )}
              {r.leader?.change_pct != null && (
                <span className={`shrink-0 font-mono text-[9px] tabular-nums ${pctClass(r.leader.change_pct)}`}>
                  {fmtStockPct(r.leader.change_pct)}
                </span>
              )}
              {r.leader?.symbol && (() => {
                const board = boardTag(r.leader!.symbol!)
                return board ? (
                  <span className={`shrink-0 inline-flex items-center justify-center h-3 px-1 rounded text-[8px] font-bold leading-none border ${board.color}`}>
                    {board.label}
                  </span>
                ) : null
              })()}
            </div>
          </div>
          <div className={`font-mono text-[10px] font-semibold ${pctClass(r.avg_pct)}`}>{fmtStockPct(r.avg_pct)}</div>
        </div>
        )
      })}
      {rows.length === 0 && <div className="rounded border border-dashed border-border py-4 text-center text-xs text-muted">暂无数据</div>}
    </div>
  )
}

// ===== 概念/行业热度卡 =====
export function HotRankCard({ title, rank, configUrl, onStockClick, onDimensionClick, activeSymbol }: {
  title: string; rank?: OverviewMarket['concept_rank']; configUrl: string;
  onStockClick?: (symbol: string, name?: string) => void;
  onDimensionClick?: (target: DimensionMembersTarget) => void;
  activeSymbol?: string;
}) {
  const hasData = (rank?.leading?.length ?? 0) > 0 || (rank?.lagging?.length ?? 0) > 0
  return (
    <section className="flex h-full flex-col rounded-card border border-border bg-surface/80 p-1.5 shadow-[0_1px_2px_hsl(var(--border)/0.4)] backdrop-blur-sm transition-shadow hover:shadow-[0_2px_8px_hsl(var(--border)/0.5)]">
      <SectionTitle icon={Flame} title={title} hint="领涨/领跌 · 点击板块看成分股" />
      {hasData ? (
        <div className="grid flex-1 min-h-0 grid-cols-2 gap-2">
          <RankColumn title="领涨" rows={rank?.leading ?? []} tone="bull" onStockClick={onStockClick} onDimensionClick={onDimensionClick} activeSymbol={activeSymbol} />
          <RankColumn title="领跌" rows={rank?.lagging ?? []} tone="bear" onStockClick={onStockClick} onDimensionClick={onDimensionClick} activeSymbol={activeSymbol} />
        </div>
      ) : (
        <div className="py-4 text-center">
          <p className="text-[11px] text-muted">未配置扩展数据源</p>
          <Link
            to={configUrl}
            className="mt-1.5 inline-block text-[11px] text-accent hover:text-accent/80 transition-colors"
          >
            前往配置 →
          </Link>
        </div>
      )}
    </section>
  )
}

// ===== 外围行情 (美期指/港股/汇率/能源/贵金属/LME) =====
// 数据源: ext_global 扩展表 (aksource /global 聚合新浪, 30 分钟调度拉取)。
// 与 MonitorWidget 同款自取数据模式 — overview 主查询不含外围行情, 避免为
// 小众 widget 拖累所有用户的主链路; 表不存在时给引导提示。
/** 行情展示顺序: 与开盘时段呼应 — 亚太(A50/恒指) → 美股隔夜 → 汇率 → 商品 */
const _GLOBAL_GROUP_ORDER = ['指数', '汇率', '能源', '贵金属', '工业金属'] as const

/** 同名标的保留 __pull_ts__ 最新一行 (同日多盘去重, 读侧收敛最新盘) */
function latestGlobalRows(rows: Record<string, any>[]): Record<string, any>[] {
  const seen = new Map<string, Record<string, any>>()
  for (const r of rows) {
    const key = String(r['名称'] ?? '')
    if (!key) continue
    const prev = seen.get(key)
    if (!prev || String(r['__pull_ts__'] ?? '') >= String(prev['__pull_ts__'] ?? '')) seen.set(key, r)
  }
  return [...seen.values()]
}

export function GlobalMarketWidget() {
  const q = useQuery({
    queryKey: ['ext-data-rows', 'ext_global', undefined, 200, '__pull_ts__:desc'],
    // 时序表默认按 __pull_ts__ 升序分页, limit=200 截断后只剩最早批次(旧值);
    // 显式按 __pull_ts__:desc 取最新批次在前, latestGlobalRows 去重才命中最新行情
    queryFn: () => api.extDataRows('ext_global', { limit: 200, sort: '__pull_ts__:desc' }),
    refetchInterval: 60_000,
    // 挂后台的看板页关闭即停; 30 分钟调度写入后 EXT_DATA_QUERY_PREFIXES
    // 失效 'ext-data-rows', 这里 60s 轮询兜底
  })
  const rows = latestGlobalRows(q.data?.rows ?? [])
  const groups = new Map<string, Record<string, any>[]>()
  for (const r of rows) {
    const g = String(r['分组'] ?? '其他')
    if (!groups.has(g)) groups.set(g, [])
    groups.get(g)!.push(r)
  }
  const ordered: string[] = _GLOBAL_GROUP_ORDER.filter(g => groups.has(g))
  for (const g of groups.keys()) if (!_GLOBAL_GROUP_ORDER.includes(g as never)) ordered.push(g)
  const lastTs = rows.reduce<string>((m, r) => {
    const t = String(r['__pull_ts__'] ?? '')
    return t > m ? t : m
  }, '')

  if (q.isLoading) {
    return <div className="flex h-full min-h-24 items-center justify-center text-[11px] text-muted">加载外围行情…</div>
  }
  if (!q.data || rows.length === 0) {
    return (
      <div className="flex h-full min-h-24 flex-col items-center justify-center gap-1 text-center">
        <p className="text-[11px] text-muted">暂无外围行情数据</p>
        <p className="text-[10px] text-muted/70">需启用扩展表 <span className="font-mono">ext_global</span> (数据页配置)</p>
      </div>
    )
  }

  return (
    <div className="space-y-2">
      {ordered.map(g => {
        const items = groups.get(g)!
        return (
          <div key={g}>
            <div className="mb-0.5 flex items-center justify-between">
              <span className="text-[10px] font-medium text-muted">{g}</span>
              <span className="text-[9px] text-muted/60">{items.length}</span>
            </div>
            <div className="grid grid-cols-2 gap-1 xl:grid-cols-3">
              {items.map(r => {
                const pct = typeof r['涨跌幅'] === 'number' ? r['涨跌幅'] : null
                const px = typeof r['现价'] === 'number' ? r['现价'] : null
                return (
                  <div
                    key={String(r['名称'])}
                    title={`${r['名称']} · 昨收 ${fmtPrice(r['昨收'])} · 高 ${fmtPrice(r['最高'])} / 低 ${fmtPrice(r['最低'])}${r['时间'] ? ` · ${r['时间']}` : ''}`}
                    className="min-w-0 rounded-md border border-border/40 bg-elevated/40 px-1.5 py-1 transition-colors hover:border-accent/30 hover:bg-elevated/70"
                  >
                    <div className="truncate text-[10px] text-foreground">{r['名称']}</div>
                    <div className="flex items-baseline justify-between gap-1 font-mono">
                      <span className="truncate text-[11px] text-foreground">{fmtPrice(px)}</span>
                      <span className={`shrink-0 text-[10px] font-semibold ${pctClass(pct)}`}>
                        {pct == null ? '—' : `${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%`}
                      </span>
                    </div>
                  </div>
                )
              })}
            </div>
          </div>
        )
      })}
      {lastTs && (
        <div className="pt-0.5 text-right text-[9px] text-muted/50">
          拉取 {lastTs.replace('T', ' ').slice(5, 16)}
        </div>
      )}
    </div>
  )
}

// ===== 监控中心小组件 — 前 10 条触发记录 =====
const _SOURCE_BADGE: Record<string, string> = {
  strategy: 'bg-amber-400/10 text-amber-400',
  signal: 'bg-accent/10 text-accent',
  price: 'bg-emerald-400/10 text-emerald-400',
  market: 'bg-purple-500/10 text-purple-400',
  sector: 'bg-cyan-500/10 text-cyan-700 dark:text-cyan-300',
}
const _SOURCE_LABEL: Record<string, string> = {
  strategy: '策略', signal: '信号', price: '价格', market: '异动', sector: '板块',
}
const _SEVERITY_BAR: Record<string, string> = {
  info: 'bg-accent/40', warn: 'bg-warning', critical: 'bg-danger',
}

export function MonitorWidget({ onStockClick, activeSymbol }: {
  onStockClick: (event: AlertEvent, navList?: NavItem[]) => void
  activeSymbol?: string
}) {
  const navigate = useNavigate()
  const customNames = useCustomSignalNames()
  const alerts = useQuery({
    queryKey: ['alerts', ''],
    queryFn: () => api.alertsList({ days: 7, limit: 10 }),
    refetchInterval: 10000,
  })
  const events: AlertEvent[] = alerts.data?.alerts ?? []
  // 切股导航列表: 有 symbol 的触发记录
  const alertNav = toNavItems(events.filter((ev): ev is AlertEvent & { symbol: string } => !!ev.symbol))

  if (events.length === 0) {
    return (
      <div className="mt-1 py-6 text-center text-[11px] text-muted">暂无触发记录</div>
    )
  }

  return (
    <>
      <div className="mt-1 space-y-1.5">
        {events.map((ev, i) => {
          const sev = _SEVERITY_BAR[ev.severity ?? 'info'] ?? _SEVERITY_BAR.info
          const pct = ev.change_pct ?? 0
          const isStrategy = ev.source === 'strategy'
          const isSector = ev.source === 'sector'
          const sname = isStrategy ? strategyName(ev.message ?? '') : ''
          const eventMeta = strategyEventMeta(ev.type)
          return (
            <motion.div
              key={`${ev.ts}-${i}`}
              initial={{ opacity: 0, y: -8, scale: 0.98 }}
              animate={{ opacity: 1, y: 0, scale: 1 }}
              transition={{ duration: 0.3, delay: Math.min(i * 0.03, 0.3) }}
              className={`relative overflow-hidden rounded-md border pl-2.5 pr-2 py-1.5 transition-colors ${ev.symbol && ev.symbol === activeSymbol ? 'border-accent/40 bg-accent/5' : 'border-border/40 bg-surface/60 hover:border-border hover:bg-surface'}`}
            >
              <div className={cn('absolute left-0 top-0 h-full w-0.5', sev)} />
              {/* 第一行: 代码 + 名称 + 价格 + 涨跌幅 (点击代码/名称弹日K) */}
              <div className="flex items-center gap-1.5">
                <button
                  onClick={() => isSector ? navigate('/monitor') : ev.symbol && onStockClick(ev, alertNav)}
                  title={isSector ? '在监控中心查看板块告警' : ev.symbol ? `查看 ${ev.symbol} 日K` : undefined}
                  className={`inline-flex items-center gap-1 min-w-0 shrink-0 rounded hover:bg-elevated/60 transition-colors -mx-0.5 px-0.5 ${isSector || ev.symbol ? 'cursor-pointer' : 'cursor-default'}`}
                >
                  <span className="font-mono text-[10px] font-medium text-foreground/80 hover:text-accent">{ev.symbol?.replace(/\.(SH|SZ|BJ)$/, '')}</span>
                  {ev.symbol && (() => {
                    const board = boardTag(ev.symbol)
                    return board && (
                      <span className={`inline-flex items-center justify-center h-3 w-3 rounded text-[7px] font-bold leading-none border ${board.color}`}>
                        {board.label}
                      </span>
                    )
                  })()}
                  {ev.name && <span className="text-[10px] text-secondary truncate max-w-[5rem] hover:text-foreground">{ev.name}</span>}
                </button>
                <span className="flex-1" />
                {ev.price != null && (
                  <span className="text-[10px] font-mono text-foreground/60 shrink-0">{fmtPrice(ev.price)}</span>
                )}
                {ev.change_pct != null && (
                  <span className={cn('text-[10px] font-mono font-medium shrink-0 w-12 text-right', pct >= 0 ? 'text-danger' : 'text-bear')}>
                    {fmtPct(pct)}
                  </span>
                )}
              </div>
              {/* 第二行: 策略类型走新格式, 其他走旧格式 */}
              {isStrategy ? (
                <>
                  {ev.symbol ? (
                    <div className="mt-0.5 flex min-w-0 items-center gap-1.5">
                      <span className={cn('shrink-0 text-[9px] font-medium', eventMeta.className)}>
                        {eventMeta.action}
                      </span>
                      {sname
                        ? <span className="truncate text-[9px] font-medium text-amber-400">「{sname}」</span>
                        : ev.message && <span className="truncate text-[9px] text-muted">{ev.message}</span>}
                      <span className="flex-1" />
                      <span className="text-[8px] text-muted/50 shrink-0 font-mono">
                        {ev.ts ? new Date(ev.ts).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : ''}
                      </span>
                    </div>
                  ) : (
                    <div className="mt-0.5 flex min-w-0 items-center gap-1.5">
                      <span className="truncate text-[9px] text-muted">{ev.message}</span>
                      <span className="flex-1" />
                      <span className="text-[8px] text-muted/50 shrink-0 font-mono">
                        {ev.ts ? new Date(ev.ts).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : ''}
                      </span>
                    </div>
                  )}
                  {ev.signals && ev.signals.length > 0 && (
                    <div className="mt-1 flex flex-wrap gap-1">
                      {ev.signals.map(signal => (
                        <span key={signal} className="rounded bg-accent/8 px-1 py-px text-[8px] text-accent/80">{cnSignal(signal, customNames)}</span>
                      ))}
                    </div>
                  )}
                </>
              ) : (
                <>
                  <div className="mt-0.5 flex items-center gap-1.5">
                    <span className={cn('shrink-0 rounded px-1 py-px text-[8px] font-medium', _SOURCE_BADGE[ev.source] ?? 'bg-elevated text-muted')}>
                      {_SOURCE_LABEL[ev.source] ?? ev.source}
                    </span>
                    {ev.message && (
                      <span className="text-[9px] text-muted truncate flex-1">{ev.message}</span>
                    )}
                    <span className="text-[8px] text-muted/50 shrink-0 font-mono">
                      {ev.ts ? new Date(ev.ts).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : ''}
                    </span>
                  </div>
                  {ev.signals && ev.signals.length > 0 && (
                    <div className="mt-1 flex flex-wrap gap-1">
                      {ev.signals.map((s, j) => (
                        <span key={j} className="rounded bg-accent/8 px-1 py-px text-[8px] text-accent/80">{cnSignal(s, customNames)}</span>
                      ))}
                    </div>
                  )}
                </>
              )}
            </motion.div>
          )
        })}
      </div>
    </>
  )
}

// ===== 板块资金流排行 (ext_fund_flow_board, 30min 粒度) =====
// 与概念/行业热度(价格维度)互补的资金维度: 净流入/流出 Top 板块红绿条形。
/** 同名板块保留 __pull_ts__ 最新一行 (一次拉多批时去重) */
function latestRowsByName(rows: Record<string, any>[], nameKey = '板块名称'): Record<string, any>[] {
  const seen = new Map<string, Record<string, any>>()
  for (const r of rows) {
    const key = String(r[nameKey] ?? '')
    if (!key) continue
    const prev = seen.get(key)
    if (!prev || String(r['__pull_ts__'] ?? '') >= String(prev['__pull_ts__'] ?? '')) seen.set(key, r)
  }
  return [...seen.values()]
}

/** 净流入额(元)格式化: 亿/万 */
function fmtFlow(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—'
  const abs = Math.abs(v)
  if (abs >= 1e8) return `${(v / 1e8).toFixed(2)}亿`
  if (abs >= 1e4) return `${(v / 1e4).toFixed(0)}万`
  return v.toFixed(0)
}

export function BoardFlowWidget() {
  const q = useQuery({
    queryKey: ['ext-data-rows', 'ext_fund_flow_board', undefined, 1000, '__pull_ts__:desc'],
    queryFn: () => api.extDataRows('ext_fund_flow_board', { limit: 1000, sort: '__pull_ts__:desc' }),
    refetchInterval: 120_000,
  })
  const rows = latestRowsByName(q.data?.rows ?? [])
  const withFlow = rows.filter(r => typeof r['净流入'] === 'number')
  const sorted = [...withFlow].sort((a, b) => (b['净流入'] as number) - (a['净流入'] as number))
  const inflow = sorted.slice(0, 8)
  const outflow = sorted.slice(-6).reverse()
  const maxAbs = Math.max(1, ...withFlow.map(r => Math.abs(r['净流入'] as number)))
  const lastTs = rows.reduce<string>((m, r) => {
    const t = String(r['__pull_ts__'] ?? '')
    return t > m ? t : m
  }, '')

  if (q.isLoading) {
    return <div className="flex h-full min-h-24 items-center justify-center text-[11px] text-muted">加载板块资金流…</div>
  }
  if (rows.length === 0) {
    return (
      <div className="flex h-full min-h-24 flex-col items-center justify-center gap-1 text-center">
        <p className="text-[11px] text-muted">暂无板块资金流数据</p>
        <p className="text-[10px] text-muted/70">需启用扩展表 <span className="font-mono">ext_fund_flow_board</span></p>
      </div>
    )
  }

  const bar = (r: Record<string, any>, positive: boolean) => {
    const v = r['净流入'] as number
    const w = Math.max(2, Math.round(Math.abs(v) / maxAbs * 100))
    const pct = typeof r['净流入率'] === 'number' ? r['净流入率'] : null
    return (
      <div key={String(r['板块名称'])} className="min-w-0">
        <div className="flex items-baseline justify-between gap-1">
          <span className="truncate text-[10px] text-foreground">{r['板块名称']}</span>
          <span className={`shrink-0 font-mono text-[10px] font-semibold ${pctClass(pct)}`}>{fmtFlow(v)}</span>
        </div>
        <div className="mt-0.5 h-1 overflow-hidden rounded-full bg-elevated/60">
          <div
            className={positive ? 'h-full rounded-full bg-bull/70' : 'h-full rounded-full bg-bear/70'}
            style={{ width: `${w}%` }}
          />
        </div>
      </div>
    )
  }

  return (
    <div className="space-y-2">
      <div>
        <div className="mb-1 text-[10px] font-medium text-bull">净流入</div>
        <div className="space-y-1.5">{inflow.map(r => bar(r, true))}</div>
      </div>
      {outflow.length > 0 && (
        <div className="pt-1 border-t border-border/60">
          <div className="mb-1 text-[10px] font-medium text-bear">净流出</div>
          <div className="space-y-1.5">{outflow.map(r => bar(r, false))}</div>
        </div>
      )}
      {lastTs && (
        <div className="pt-0.5 text-right text-[9px] text-muted/50">拉取 {lastTs.replace('T', ' ').slice(5, 16)}</div>
      )}
    </div>
  )
}

// ===== 外围行情分时走势 (ext_global 当日 2 分钟批次) =====
// 复用 GlobalMarketWidget 已落盘的当日批次画 sparkline; 全量一次拉
// (今日 ~5000 行, limit 20000 内), 90s 轮询。
const _GLOBAL_TREND_SYMBOLS = ['富时A50期货', '恒生指数', 'COMEX黄金', '道琼斯'] as const

/** SVG sparkline: 归一化折线 + 尾点 */
function Sparkline({ values, positive }: { values: number[]; positive: boolean }) {
  if (values.length < 2) return <div className="h-6" />
  const min = Math.min(...values)
  const max = Math.max(...values)
  const span = max - min || 1
  const w = 100
  const h = 24
  const pts = values.map((v, i) => `${(i / (values.length - 1) * w).toFixed(1)},${(h - 2 - (v - min) / span * (h - 4)).toFixed(1)}`)
  const color = positive ? 'var(--color-bull, #ef4444)' : 'var(--color-bear, #22c55e)'
  const last = pts[pts.length - 1].split(',')
  return (
    <svg viewBox={`0 0 ${w} ${h}`} className="h-6 w-full" preserveAspectRatio="none">
      <polyline
        points={pts.join(' ')}
        fill="none"
        stroke={color}
        strokeWidth="1.2"
        vectorEffect="non-scaling-stroke"
      />
      <circle cx={last[0]} cy={last[1]} r="1.6" fill={color} vectorEffect="non-scaling-stroke" />
    </svg>
  )
}

export function GlobalTrendWidget() {
  const q = useQuery({
    queryKey: ['ext-data-rows', 'ext_global', 'trend', 20000],
    queryFn: () => api.extDataRows('ext_global', { limit: 20000, sort: '__pull_ts__:desc' }),
    refetchInterval: 90_000,
  })
  const rows = q.data?.rows ?? []
  // 按名称归组, 时间升序排好当日走势
  const series = new Map<string, { t: string[]; v: number[] }>()
  for (const r of rows) {
    const name = String(r['名称'] ?? '')
    const px = r['现价']
    const ts = String(r['__pull_ts__'] ?? '')
    if (!name || typeof px !== 'number' || !ts) continue
    if (!_GLOBAL_TREND_SYMBOLS.includes(name as never)) continue
    const s = series.get(name) ?? { t: [], v: [] }
    s.t.push(ts)
    s.v.push(px)
    series.set(name, s)
  }

  if (q.isLoading) {
    return <div className="flex h-full min-h-24 items-center justify-center text-[11px] text-muted">加载分时走势…</div>
  }
  if (series.size === 0) {
    return (
      <div className="flex h-full min-h-24 flex-col items-center justify-center gap-1 text-center">
        <p className="text-[11px] text-muted">暂无外围行情分时数据</p>
        <p className="text-[10px] text-muted/70">需启用扩展表 <span className="font-mono">ext_global</span> (2 分钟调度)</p>
      </div>
    )
  }

  return (
    <div className="space-y-1.5">
      {_GLOBAL_TREND_SYMBOLS.filter(n => series.has(n)).map(name => {
        const s = series.get(name)!
        const first = s.v[0]
        const last = s.v[s.v.length - 1]
        const chg = first ? (last - first) / first * 100 : null
        return (
          <div key={name} className="rounded-md border border-border/40 bg-elevated/40 px-1.5 py-1">
            <div className="flex items-baseline justify-between gap-1">
              <span className="truncate text-[10px] text-foreground">{name}</span>
              <div className="flex items-baseline gap-1.5 font-mono">
                <span className="text-[11px] text-foreground">{fmtPrice(last)}</span>
                <span className={`text-[10px] font-semibold ${pctClass(chg)}`}>
                  {chg == null ? '—' : `${chg >= 0 ? '+' : ''}${chg.toFixed(2)}%`}
                </span>
              </div>
            </div>
            <Sparkline values={s.v} positive={(chg ?? 0) >= 0} />
            <div className="flex justify-between text-[8px] text-muted/50 font-mono">
              <span>{s.t[0]?.slice(11, 16)}</span>
              <span>{s.t[s.t.length - 1]?.slice(11, 16)}</span>
            </div>
          </div>
        )
      })}
    </div>
  )
}

// ===== 亏钱效应监控 (zt/dt/zb 三池聚合) =====
// 情绪雷达的反面: 涨停/跌停比、炸板率、炸板数 — 数值越差越要防守。
export function LossSentimentWidget() {
  const q = useQuery({
    queryKey: ['ext-data-rows', 'zt-dt-zb', 'latest'],
    queryFn: async () => {
      const [zt, dt, zb] = await Promise.all([
        api.extDataRows('ext_zt_pool', { limit: 500, sort: '__pull_ts__:desc' }),
        api.extDataRows('ext_dt_pool', { limit: 500, sort: '__pull_ts__:desc' }),
        api.extDataRows('ext_zb_pool', { limit: 500, sort: '__pull_ts__:desc' }),
      ])
      return { zt, dt, zb }
    },
    refetchInterval: 120_000,
  })
  const latestCount = (d?: { rows: Record<string, any>[] }) => {
    const rows = d?.rows ?? []
    if (rows.length === 0) return { count: 0, ts: '' }
    const latest = String(rows[0]['__pull_ts__'] ?? '')
    const batch = rows.filter(r => String(r['__pull_ts__'] ?? '') === latest)
    return { count: batch.length, ts: latest }
  }
  const zt = latestCount(q.data?.zt)
  const dt = latestCount(q.data?.dt)
  const zb = latestCount(q.data?.zb)
  const total = zt.count + dt.count
  // 涨停占比(涨跌停比): >0.7 偏多头, <0.5 亏钱效应明显
  const ztRatio = total > 0 ? zt.count / total : null
  // 炸板率: 炸板 / (涨停 + 炸板), >0.4 说明封板质量差
  const sealedPlusBroken = zt.count + zb.count
  const brokenRate = sealedPlusBroken > 0 ? zb.count / sealedPlusBroken : null
  const tone = (v: number | null, good: number, bad: number) =>
    v == null ? 'text-muted' : v >= good ? 'text-bull' : v <= bad ? 'text-bear' : 'text-warning'

  if (q.isLoading) {
    return <div className="flex h-full min-h-24 items-center justify-center text-[11px] text-muted">加载亏钱效应…</div>
  }
  if (total === 0 && zb.count === 0) {
    return (
      <div className="flex h-full min-h-24 flex-col items-center justify-center gap-1 text-center">
        <p className="text-[11px] text-muted">暂无涨跌停池数据</p>
        <p className="text-[10px] text-muted/70">需启用扩展表 <span className="font-mono">ext_zt_pool / ext_dt_pool / ext_zb_pool</span></p>
      </div>
    )
  }

  return (
    <div className="space-y-2">
      <div className="grid grid-cols-3 gap-1.5">
        <MiniMetric label="涨停" value={`${zt.count}`} cls="text-bull" />
        <MiniMetric label="跌停" value={`${dt.count}`} cls="text-bear" />
        <MiniMetric label="炸板" value={`${zb.count}`} cls="text-warning" />
      </div>
      <div className="space-y-1.5">
        <div>
          <div className="flex items-baseline justify-between">
            <span className="text-[10px] text-muted">涨停占比 (涨/(涨+跌停))</span>
            <span className={`font-mono text-[11px] font-semibold ${tone(ztRatio, 0.7, 0.5)}`}>
              {ztRatio == null ? '—' : `${(ztRatio * 100).toFixed(0)}%`}
            </span>
          </div>
          <div className="mt-0.5 h-1.5 overflow-hidden rounded-full bg-elevated/60">
            <div
              className={`h-full rounded-full ${ztRatio != null && ztRatio >= 0.7 ? 'bg-bull/70' : ztRatio != null && ztRatio <= 0.5 ? 'bg-bear/70' : 'bg-warning/70'}`}
              style={{ width: `${Math.round((ztRatio ?? 0) * 100)}%` }}
            />
          </div>
        </div>
        <div>
          <div className="flex items-baseline justify-between">
            <span className="text-[10px] text-muted">炸板率 (炸/(涨+炸))</span>
            <span className={`font-mono text-[11px] font-semibold ${brokenRate != null && brokenRate <= 0.25 ? 'text-bull' : brokenRate != null && brokenRate >= 0.45 ? 'text-bear' : 'text-warning'}`}>
              {brokenRate == null ? '—' : `${(brokenRate * 100).toFixed(0)}%`}
            </span>
          </div>
          <div className="mt-0.5 h-1.5 overflow-hidden rounded-full bg-elevated/60">
            <div
              className={`h-full rounded-full ${brokenRate != null && brokenRate <= 0.25 ? 'bg-bull/70' : brokenRate != null && brokenRate >= 0.45 ? 'bg-bear/70' : 'bg-warning/70'}`}
              style={{ width: `${Math.round((brokenRate ?? 0) * 100)}%` }}
            />
          </div>
        </div>
      </div>
      <div className="grid grid-cols-2 gap-1.5">
        <MiniMetric
          label="状态"
          value={ztRatio == null ? '—' : ztRatio >= 0.7 ? '偏多头' : ztRatio <= 0.5 ? '亏钱效应' : '中性'}
          cls={tone(ztRatio, 0.7, 0.5)}
        />
        <MiniMetric
          label="封板质量"
          value={brokenRate == null ? '—' : brokenRate <= 0.25 ? '良好' : brokenRate >= 0.45 ? '差' : '一般'}
          cls={brokenRate != null && brokenRate <= 0.25 ? 'text-bull' : brokenRate != null && brokenRate >= 0.45 ? 'text-bear' : 'text-warning'}
        />
      </div>
      {zt.ts && (
        <div className="text-right text-[9px] text-muted/50">快照 {zt.ts.replace('T', ' ').slice(5, 16)}</div>
      )}
    </div>
  )
}
