import { useEffect, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { LineChart, Pause, Play, X } from 'lucide-react'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { Modal } from '@/components/Modal'
import { rankApi, rankKey, rankListKey, type RankBinding, type RankPreview, type RankSource } from './rankExecutionClient'

const input = 'mt-1 w-full rounded-btn border border-border bg-base px-3 py-2 text-xs outline-none focus:border-accent/50'
const button = 'rounded-btn border border-border px-3 py-1.5 text-xs hover:bg-elevated disabled:opacity-40'
const reasonLabels: Record<string, string> = { rank_entry: '排名入选买入', rank_exit: '排名调出卖出', rank_rebalance: '渐进调仓', risk_stop: '止损/止盈卖出', drawdown_breaker: '回撤熔断' }

function SnapshotDetails({ preview }: { preview: RankPreview }) {
  const s = preview.snapshot
  const topWeights = Object.entries(s.weights).sort((a, b) => b[1] - a[1]).slice(0, 5)
  return <div className="space-y-3 rounded-card border border-border bg-base/40 p-3 text-xs">
    <div className="flex flex-wrap items-center gap-2"><strong>{s.name}</strong><code className="text-[10px] text-muted">快照 {preview.revision.slice(0, 10)}</code></div>
    <dl className="grid grid-cols-2 gap-x-4 gap-y-2">
      <div><dt className="text-muted">目标持仓</dt><dd>{s.top_k} 只</dd></div>
      <div><dt className="text-muted">每日调仓上限</dt><dd>最多换 {s.max_daily_trades} 只（卖{Math.floor(s.max_daily_trades / 2)}买{Math.ceil(s.max_daily_trades / 2)}）</dd></div>
      <div><dt className="text-muted">仓位敞口</dt><dd>{Math.round(s.max_exposure_pct * 100)}%</dd></div>
      <div><dt className="text-muted">初始资金</dt><dd>{s.initial_capital.toLocaleString('zh-CN')} 元</dd></div>
      <div className="col-span-2"><dt className="text-muted">费用</dt><dd>佣金万 {(s.fees.commission_pct * 10000).toFixed(2)} · 印花税千 {(s.fees.stamp_tax_pct * 1000).toFixed(2)} · 滑点 {s.fees.slippage_bps} bps</dd></div>
      {s.risk && <div className="col-span-2"><dt className="text-muted">下单前风控</dt><dd>熔断 {(s.risk.drawdown_threshold * 100).toFixed(0)}% · 单票 {(s.risk.max_single * 100).toFixed(0)}% · 行业 {(s.risk.max_sector * 100).toFixed(0)}% · 止损 {(s.risk.stop_loss_pct * 100).toFixed(0)}% · 止盈 {(s.risk.take_profit_pct * 100).toFixed(0)}%</dd></div>}
      <div className="col-span-2"><dt className="text-muted">权重前五</dt><dd>{topWeights.map(([k, v]) => `${k} ${(v * 100).toFixed(1)}%`).join(' · ')}</dd></div>
    </dl>
    <details><summary className="cursor-pointer text-muted">与历史回测的差异</summary><ul className="mt-2 list-disc space-y-1 pl-4 text-[11px] leading-relaxed text-muted">{preview.differences.map(d => <li key={d}>{d}</li>)}</ul></details>
  </div>
}

function BindingDialog({ account, binding, onClose }: { account: string; binding: RankBinding | null; onClose: () => void }) {
  const qc = useQueryClient()
  const presetsQ = useQuery({ queryKey: ['factor-rank', 'presets'], queryFn: api.factorRankPresets, staleTime: 300_000 })
  const [preset, setPreset] = useState(binding?.snapshot.preset ?? '')
  const [topK, setTopK] = useState(String(binding?.snapshot.top_k ?? 10))
  const [maxDaily, setMaxDaily] = useState(String(binding?.snapshot.max_daily_trades ?? 2))
  const [exposure, setExposure] = useState(String(binding?.snapshot.max_exposure_pct ?? 1))
  const [drawdownThreshold, setDrawdownThreshold] = useState(String(binding?.snapshot.risk?.drawdown_threshold ?? 0.10))
  const [maxSingle, setMaxSingle] = useState(String(binding?.snapshot.risk?.max_single ?? 0.15))
  const [maxSector, setMaxSector] = useState(String(binding?.snapshot.risk?.max_sector ?? 0.30))
  const [stopLoss, setStopLoss] = useState(String(binding?.snapshot.risk?.stop_loss_pct ?? 0.08))
  const [takeProfit, setTakeProfit] = useState(String(binding?.snapshot.risk?.take_profit_pct ?? 0.20))
  const [trailPct, setTrailPct] = useState(String(binding?.snapshot.risk?.trail_pct ?? 0.08))
  const [preview, setPreview] = useState<{ source: RankSource; value: RankPreview } | null>(null)
  const [error, setError] = useState('')
  const [disableLegacy, setDisableLegacy] = useState(false)

  const num = (v: string) => { const n = Number(v); return Number.isFinite(n) ? n : undefined }
  const buildSource = (): RankSource | null => {
    if (!preset) return null
    return {
      preset,
      top_k: num(topK) ?? 10,
      max_daily_trades: num(maxDaily) ?? 2,
      max_exposure_pct: num(exposure) ?? 1,
      drawdown_threshold: num(drawdownThreshold),
      max_single: num(maxSingle),
      max_sector: num(maxSector),
      stop_loss_pct: num(stopLoss),
      take_profit_pct: num(takeProfit),
      trail_pct: num(trailPct),
    }
  }

  const previewM = useMutation({ mutationFn: async (source: RankSource) => ({ source, value: await rankApi.preview(account, source) }), onSuccess: value => { setPreview(value); setError('') }, onError: e => setError(e.message) })
  const bindM = useMutation({ mutationFn: () => rankApi.bind(account, preview!.source, preview!.value.revision, disableLegacy), onSuccess: async result => {
    qc.setQueryData(rankKey(account), result)
    await Promise.all([qc.invalidateQueries({ queryKey: QK.paperAll }), qc.invalidateQueries({ queryKey: rankListKey })])
    onClose()
  }, onError: e => setError(e.message) })
  const busy = bindM.isPending || previewM.isPending
  const presets = presetsQ.data?.presets ?? {}
  const defaultPreset = presetsQ.data?.default ?? ''

  return <Modal onClose={() => { if (!busy) onClose() }} closeOnBackdrop={!busy} ariaLabel="绑定量化投研排名跟单" panelClassName="flex max-h-[88vh] w-[94vw] max-w-2xl flex-col overflow-hidden rounded-card border border-border bg-surface shadow-xl">
    <div className="min-h-0 space-y-4 overflow-y-auto p-5">
      <div className="flex items-center justify-between gap-3"><h3 className="text-sm font-semibold">{binding ? '重新绑定排名快照' : '绑定量化投研排名跟单'}</h3><button className={button} onClick={onClose} disabled={busy} aria-label="关闭"><X className="h-4 w-4" /></button></div>
      <p className="text-[11px] leading-relaxed text-muted">使用独立、无持仓和待成交委托的账户。收盘后按当日综合得分排名取目标持仓，跌出排名卖出、新进排名买入，每日渐进调仓。参数冻结后，权重方案调整不会改变本账户。</p>
      <label className="block text-xs text-muted">权重方案<select aria-label="权重方案" className={input} value={preset} disabled={busy} onChange={e => { setPreset(e.target.value); setPreview(null) }}>
        <option value="">{presetsQ.isPending ? '加载中…' : '请选择权重方案'}</option>
        {Object.keys(presets).map(p => <option value={p} key={p}>{p}</option>)}
      </select>{!presetsQ.isPending && !presetsQ.isError && !Object.keys(presets).length && <span className="mt-1 block">暂无权重方案</span>}{presetsQ.isError && <span role="alert" className="text-danger">{presetsQ.error.message}</span>}{defaultPreset && !preset && <span className="mt-1 block text-muted">默认方案：{defaultPreset}</span>}</label>
      <div className="grid grid-cols-3 gap-3">
        <label className="block text-xs text-muted">目标持仓数<input aria-label="目标持仓数" type="number" min={1} max={50} className={input} value={topK} disabled={busy} onChange={e => { setTopK(e.target.value); setPreview(null) }} /></label>
        <label className="block text-xs text-muted">每日调仓上限<input aria-label="每日调仓上限" type="number" min={1} max={20} className={input} value={maxDaily} disabled={busy} onChange={e => { setMaxDaily(e.target.value); setPreview(null) }} /></label>
        <label className="block text-xs text-muted">仓位敞口 (0~1)<input aria-label="仓位敞口" type="number" min={0.1} max={1} step={0.05} className={input} value={exposure} disabled={busy} onChange={e => { setExposure(e.target.value); setPreview(null) }} /></label>
      </div>
      <details className="rounded-btn border border-border bg-base/30 p-3">
        <summary className="cursor-pointer text-xs text-muted">下单前风控门槛（可选，留空用默认）</summary>
        <div className="mt-3 grid grid-cols-3 gap-3">
          <label className="block text-xs text-muted">回撤熔断 (0.05~0.3)<input aria-label="回撤熔断" type="number" min={0.05} max={0.3} step={0.01} className={input} value={drawdownThreshold} disabled={busy} onChange={e => { setDrawdownThreshold(e.target.value); setPreview(null) }} /></label>
          <label className="block text-xs text-muted">单票仓位上限 (0.05~0.5)<input aria-label="单票仓位上限" type="number" min={0.05} max={0.5} step={0.01} className={input} value={maxSingle} disabled={busy} onChange={e => { setMaxSingle(e.target.value); setPreview(null) }} /></label>
          <label className="block text-xs text-muted">行业仓位上限 (0.1~0.6)<input aria-label="行业仓位上限" type="number" min={0.1} max={0.6} step={0.01} className={input} value={maxSector} disabled={busy} onChange={e => { setMaxSector(e.target.value); setPreview(null) }} /></label>
          <label className="block text-xs text-muted">固定止损 (0.02~0.3)<input aria-label="固定止损" type="number" min={0.02} max={0.3} step={0.01} className={input} value={stopLoss} disabled={busy} onChange={e => { setStopLoss(e.target.value); setPreview(null) }} /></label>
          <label className="block text-xs text-muted">移动止盈激活线 (0.05~0.5)<input aria-label="移动止盈激活线" type="number" min={0.05} max={0.5} step={0.01} className={input} value={takeProfit} disabled={busy} onChange={e => { setTakeProfit(e.target.value); setPreview(null) }} /></label>
          <label className="block text-xs text-muted">跟踪回撤 (0.02~0.3)<input aria-label="跟踪回撤" type="number" min={0.02} max={0.3} step={0.01} className={input} value={trailPct} disabled={busy} onChange={e => { setTrailPct(e.target.value); setPreview(null) }} /></label>
        </div>
      </details>
      <button className={`${button} flex items-center gap-1 text-accent`} disabled={!preset || busy} onClick={() => { const source = buildSource(); if (source) { setPreview(null); previewM.mutate(source) } }}><LineChart className="h-3.5 w-3.5" />{previewM.isPending ? '核对中…' : '预览并核对参数'}</button>
      {preview && <SnapshotDetails preview={preview.value} />}
      {preview && <label className="flex items-start gap-2 text-[11px] leading-relaxed text-muted"><input type="checkbox" className="mt-0.5" checked={disableLegacy} disabled={busy} onChange={e => setDisableLegacy(e.target.checked)} />绑定时停用本账户的旧事件跟单规则，避免两套来源重复下单。</label>}
    </div>
    {(preview || error) && <div className="shrink-0 space-y-2 border-t border-border bg-surface px-5 py-3">
      {error && <div role="alert" className="rounded-btn bg-danger/10 p-2 text-xs text-danger">{error}</div>}
      {preview && <button className="w-full rounded-btn bg-accent px-3 py-2 text-xs font-medium text-white disabled:opacity-40" disabled={busy} onClick={() => bindM.mutate()}>{bindM.isPending ? '绑定中…' : '确认参数并启用跟单'}</button>}
    </div>}
  </Modal>
}

function AccountAttribution({ account }: { account: string }) {
  const q = useQuery({ queryKey: ['factor-rank', 'attribution-account', account], queryFn: () => api.factorRankAttributionAccount(account), staleTime: 300_000 })
  if (q.isPending) return <p className="text-xs text-muted">加载账户归因…</p>
  if (q.isError) return <div className="text-xs text-danger">归因加载失败：{q.error.message}</div>
  const d = q.data
  if (!d) return null
  const pct = (v: number | null | undefined, digits = 2) => v == null ? '—' : `${(v * 100).toFixed(digits)}%`
  const money = (v: number | undefined) => v == null ? '—' : `¥${v.toLocaleString('zh-CN', { maximumFractionDigits: 0 })}`
  return <div className="space-y-3 text-xs">
    {d.note && <p className="text-muted">{d.note}</p>}
    {d.nav && <dl className="grid grid-cols-2 gap-x-4 gap-y-1 sm:grid-cols-4">
      <div><dt className="text-muted">区间收益</dt><dd>{pct(d.nav.period_return)}</dd></div>
      <div><dt className="text-muted">超额收益</dt><dd>{pct(d.nav.excess_return)}</dd></div>
      <div><dt className="text-muted">年化收益</dt><dd>{pct(d.nav.annualized_return)}</dd></div>
      <div><dt className="text-muted">最大回撤</dt><dd>{pct(d.nav.max_drawdown)}</dd></div>
    </dl>}
    {d.brinson && <div>
      <div className="font-medium">Brinson 归因（基准=全市场等权）</div>
      <dl className="grid grid-cols-3 gap-2">
        <div><dt className="text-muted">配置效应</dt><dd>{pct(d.brinson.allocation, 3)}</dd></div>
        <div><dt className="text-muted">选择效应</dt><dd>{pct(d.brinson.selection, 3)}</dd></div>
        <div><dt className="text-muted">交互效应</dt><dd>{pct(d.brinson.interaction, 3)}</dd></div>
      </dl>
      <div className="mt-1 text-muted">组合 {pct(d.brinson.portfolio_return)} · 基准 {pct(d.brinson.benchmark_return)} · 超额 {pct(d.brinson.excess_return)}</div>
    </div>}
    {d.cost && <div>
      <div className="font-medium">真实成本</div>
      <div className="text-muted">总费用 {money(d.cost.realized_total_fee)} · 换手 {d.cost.turnover == null ? '—' : pct(d.cost.turnover, 1)} · 成本拖累 {d.cost.cost_drag_bps == null ? '—' : `${d.cost.cost_drag_bps} bps`}</div>
    </div>}
    {d.factor?.factors?.length ? <div>
      <div className="font-medium">风格因子贡献</div>
      {d.factor.factors.slice(0, 5).map(f => <div key={f.factor} className="flex justify-between text-muted"><span>{f.factor}</span><span>{pct(f.contribution, 3)}</span></div>)}
    </div> : null}
  </div>
}

export function RankExecutionPanel({ account }: { account: string }) {
  const qc = useQueryClient()
  const query = useQuery({ queryKey: rankKey(account), queryFn: () => rankApi.state(account), refetchInterval: 15_000, retry: false })
  const [open, setOpen] = useState(false)
  const binding = query.data?.binding
  const toggle = useMutation({ mutationFn: () => rankApi.enabled(account, !binding?.enabled), onSuccess: data => {
    qc.setQueryData(rankKey(account), data)
    void qc.invalidateQueries({ queryKey: rankListKey })
  } })
  const lastOrder = binding?.events.find(e => e.order_id)?.order_id
  const stamp = `${binding?.last_bar ?? ''}|${lastOrder ?? ''}`
  const observed = useRef<string | undefined>()
  useEffect(() => {
    if (stamp !== '|' && stamp !== observed.current) {
      observed.current = stamp
      void qc.invalidateQueries({ queryKey: QK.paperOrders(account) })
      void qc.invalidateQueries({ queryKey: QK.paperOverview(account) })
      void qc.invalidateQueries({ queryKey: QK.paperCompare })
    }
  }, [stamp, account, qc])
  return <section className="space-y-3 rounded-card border border-accent/25 bg-surface p-4" aria-label="量化投研排名跟单">
    <div className="flex flex-wrap items-center justify-between gap-2"><h3 className="flex items-center gap-1.5 text-sm font-medium"><LineChart className="h-4 w-4 text-accent" />量化投研排名跟单</h3><button className={button} disabled={query.isPending || query.isError} onClick={() => setOpen(true)}>{binding ? '重新绑定' : '绑定排名快照'}</button></div>
    {query.isPending && <p className="text-xs text-muted">读取跟单状态…</p>}
    {query.isError && <div role="alert" className="text-xs text-danger">{query.error.message}<button className={`${button} ml-2`} onClick={() => query.refetch()}>重试</button></div>}
    {!query.isPending && !query.isError && !binding && <p className="text-[11px] leading-relaxed text-muted">按量化投研综合得分排名持有 top_k 组合，收盘确认后次日开盘自动调仓，运行不依赖页面保持打开。</p>}
    {binding && <>
      <div className="flex items-start justify-between gap-2"><div className="min-w-0"><div className="truncate text-xs font-medium">{binding.snapshot.name} · {binding.enabled ? '已启用' : binding.status === 'blocked' ? '已阻止执行' : '已暂停'}</div><p className="mt-1 text-[11px] leading-relaxed text-muted">{binding.message}</p></div><button className={`${button} flex shrink-0 items-center gap-1`} disabled={toggle.isPending} onClick={() => toggle.mutate()}>{binding.enabled ? <Pause className="h-3 w-3" /> : <Play className="h-3 w-3" />}{binding.enabled ? '暂停' : '恢复'}</button></div>
      <div className="text-[10px] text-muted">目标 {binding.snapshot.top_k} 只 · 每日换 {binding.snapshot.max_daily_trades} 只 · 最近处理：{binding.last_bar || '尚未处理'} · 快照 {binding.revision.slice(0, 10)}</div>
      <details><summary className="cursor-pointer text-xs text-accent">参数与差异</summary><div className="mt-2"><SnapshotDetails preview={binding} /></div></details>
      <p className="text-[10px] leading-relaxed text-muted">请勿在本账户手动下单或启用旧规则；检测到其他来源委托会暂停跟单。暂停不撤销已有委托，请在订单列表处理。</p>
      <details><summary className="cursor-pointer text-xs text-muted">最近执行记录 ({binding.events.length})</summary><div className="mt-2 max-h-44 space-y-2 overflow-y-auto text-[10px] text-muted">{!binding.events.length && <div>暂无委托决策</div>}{binding.events.map((e, i) => <div key={`${e.at}-${i}`} className="break-words">{e.at.slice(5, 19).replace('T', ' ')} · {e.symbol || '—'} · {e.side === 'buy' ? '买入' : e.side === 'sell' ? '卖出' : '提示'} · {reasonLabels[e.reason] || e.reason} · {e.message}</div>)}</div></details>
    </>}
    <details><summary className="cursor-pointer text-xs text-muted">账户绩效归因（真实成交/持仓口径）</summary><div className="mt-2"><AccountAttribution account={account} /></div></details>
    {toggle.isError && <p role="alert" className="text-xs text-danger">{toggle.error.message}</p>}
    {open && <BindingDialog key={account} account={account} binding={binding ?? null} onClose={() => setOpen(false)} />}
  </section>
}
