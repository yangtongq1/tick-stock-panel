import { useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Archive, ArchiveRestore, ArrowRight, Filter, FlaskConical, PenLine, Search, Sparkles, Trash2, X } from 'lucide-react'
import { Modal } from '@/components/Modal'
import { toast } from '@/components/Toast'
import { api, type FactorLibraryItem } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { refreshResourceQueries } from '@/lib/importCenter'
import { GenerateFactorStrategyDialog } from './GenerateFactorStrategyDialog'

const INPUT_CLS = 'rounded-input border border-border bg-surface px-2.5 py-1.5 text-xs focus:border-accent focus:outline-none'

const KIND_META: Record<FactorLibraryItem['kind'], { label: string; cls: string }> = {
  base: { label: '基础', cls: 'bg-elevated text-secondary' },
  virtual: { label: '虚拟', cls: 'bg-accent/10 text-accent' },
  composite: { label: '复合', cls: 'bg-bull/10 text-bull' },
  custom: { label: '自定义', cls: 'bg-amber-400/10 text-amber-500' },
  alpha101: { label: 'α101', cls: 'bg-fuchsia-500/15 text-fuchsia-400' },
}

/** 生命周期状态 (仅自定义/复合因子有): 表格状态列、筛选与详情弹窗共用。 */
const STATUS_META: Record<string, { label: string; cls: string }> = {
  active: { label: '激活', cls: 'bg-bull/10 text-bull' },
  watch: { label: '观察', cls: 'bg-amber-400/10 text-amber-500' },
  draft: { label: '草稿', cls: 'bg-base text-muted' },
  retired: { label: '退役', cls: 'bg-danger/10 text-danger/80' },
}
const BUILTIN_STATUS = { label: '内置', cls: 'bg-elevated/60 text-muted' }
const statusOf = (item: FactorLibraryItem) =>
  (item.status && STATUS_META[item.status]) || BUILTIN_STATUS

export function FactorLibrary({ onInspect, onEdit }: { onInspect: (factorId: string) => void; onEdit?: (factorId: string) => void }) {
  const [query, setQuery] = useState('')
  const [kind, setKind] = useState('all')
  const [group, setGroup] = useState('all')
  const [status, setStatus] = useState('all')
  const [view, setView] = useState<'library' | 'archive'>('library')
  const [detail, setDetail] = useState<FactorLibraryItem | null>(null)

  const lib = useQuery({
    queryKey: QK.factorLibrary('all'),
    queryFn: () => api.factorLibrary(),
    // 注册表近乎静态 (只在保存/删除自定义因子时变化, 届时主动 invalidate), 切 tab 不再闪 loading
    staleTime: 60_000,
  })
  const allFactors = lib.data?.factors ?? []
  const archivedCount = allFactors.filter(item => item.archived).length
  // 因子库隐藏已归档; 档案库只看已归档 — 归档可逆, 定义与计算均不受影响
  const factors = view === 'archive' ? allFactors.filter(item => item.archived) : allFactors.filter(item => !item.archived)

  const groups = useMemo(
    () => Array.from(new Set(factors.map(item => item.group))).sort((a, b) => a.localeCompare(b, 'zh')),
    [factors],
  )

  const queryClient = useQueryClient()
  const setArchived = useMutation({
    mutationFn: ({ id, archived }: { id: string; archived: boolean }) => api.factorArchive(id, archived),
    onSuccess: (_data, variables) => {
      toast(variables.archived ? '已归档到档案库，可随时恢复' : '已恢复到因子库', 'success')
      void refreshResourceQueries(queryClient)
    },
    onError: (error: Error) => toast(`操作失败 · ${error.message}`, 'error'),
  })

  const filtered = useMemo(() => {
    const keyword = query.trim().toLowerCase()
    return factors.filter(item => {
      if (kind !== 'all' && item.kind !== kind) return false
      if (group !== 'all' && item.group !== group) return false
      if (status !== 'all') {
        if (status === 'builtin') {
          if (item.status != null) return false
        } else if (item.status !== status) {
          return false
        }
      }
      if (keyword && !`${item.id} ${item.label} ${item.formula}`.toLowerCase().includes(keyword)) return false
      return true
    })
  }, [factors, query, kind, group, status])

  // 按分组分区展示 (粘性组标题 + 响应式卡片网格), 替代旧八列宽表
  const grouped = useMemo(() => {
    const map = new Map<string, FactorLibraryItem[]>()
    for (const item of filtered) {
      const list = map.get(item.group) ?? []
      list.push(item)
      map.set(item.group, list)
    }
    return [...map.entries()].sort(([a], [b]) => a.localeCompare(b, 'zh'))
  }, [filtered])

  return (
    <div className="flex h-full min-h-0 flex-col overflow-hidden rounded-card border border-border bg-surface/80">
      <div className="flex flex-wrap items-center gap-2 border-b border-border px-3 py-2.5">
        <div className="relative">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3 w-3 -translate-y-1/2 text-muted" />
          <input
            type="text"
            value={query}
            onChange={event => setQuery(event.target.value)}
            placeholder="搜索因子 (id / 名称 / 公式)"
            className={`${INPUT_CLS} w-56 pl-7`}
          />
        </div>
        <select value={kind} onChange={event => setKind(event.target.value)} className={`${INPUT_CLS} w-24`} aria-label="因子类型">
          <option value="all">全部类型</option>
          <option value="base">基础</option>
          <option value="virtual">虚拟</option>
          <option value="composite">复合</option>
          <option value="custom">自定义</option>
          <option value="alpha101">α101</option>
        </select>
        <select value={group} onChange={event => setGroup(event.target.value)} className={`${INPUT_CLS} w-28`} aria-label="因子分组">
          <option value="all">全部分组</option>
          {groups.map(name => <option key={name} value={name}>{name}</option>)}
        </select>
        <select value={status} onChange={event => setStatus(event.target.value)} className={`${INPUT_CLS} w-24`} aria-label="生命周期状态">
          <option value="all">全部状态</option>
          <option value="builtin">内置</option>
          <option value="active">激活</option>
          <option value="watch">观察</option>
          <option value="draft">草稿</option>
          <option value="retired">退役</option>
        </select>
        <span className="ml-auto text-[10px] text-muted">{lib.isLoading ? '加载中…' : `${filtered.length} / ${factors.length} 个因子`}</span>
        <div className="flex shrink-0 items-center rounded-btn border border-border p-0.5" role="tablist" aria-label="因子库视图">
          {([['library', '因子库'], ['archive', `档案库 ${archivedCount}`]] as const).map(([id, label]) => (
            <button key={id} type="button" role="tab" aria-selected={view === id} onClick={() => setView(id)}
              className={`rounded px-2 py-1 text-[11px] transition-colors ${view === id ? 'bg-accent/10 font-medium text-accent' : 'text-secondary hover:text-foreground'}`}>
              {label}
            </button>
          ))}
        </div>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto">
        {lib.isError && (
          <div className="m-3 rounded-btn border border-danger/30 bg-danger/10 px-3 py-2 text-sm text-danger">
            {String((lib.error as Error).message)}
          </div>
        )}
        {lib.isLoading && (
          <div className="p-6 text-center text-xs text-muted">因子库加载中…</div>
        )}
        {!lib.isLoading && !lib.isError && filtered.length === 0 && (
          <div className="p-6 text-center text-xs text-muted">
            {view === 'archive'
              ? (archivedCount > 0 ? '筛选条件下无归档因子' : '档案库为空。在因子详情里点「归档」收藏不用的因子，可随时恢复。')
              : '无匹配因子'}
          </div>
        )}
        {!lib.isLoading && grouped.length > 0 && (
          <div className="space-y-4 p-3">
            {grouped.map(([group, items]) => (
              <section key={group}>
                <header className="sticky top-0 z-10 -mx-3 mb-2 flex items-center gap-2 bg-surface/95 px-3 py-1.5 backdrop-blur-sm">
                  <span className="text-xs font-semibold text-foreground">{group}</span>
                  <span className="font-mono text-[10px] text-muted">{items.length}</span>
                  <span className="h-px flex-1 bg-border/60" aria-hidden="true" />
                </header>
                <div className="grid grid-cols-1 gap-2 md:grid-cols-2 2xl:grid-cols-3">
                  {items.map(item => (
                    <FactorCard
                      key={item.id}
                      item={item}
                      onOpen={setDetail}
                      onInspect={onInspect}
                      onEdit={onEdit}
                      onSetArchived={
                        // 归档只对盘上定义 (自定义/复合) 有意义; 内置因子无 archived 状态
                        (item.kind === 'custom' || item.kind === 'composite') && !setArchived.isPending
                          ? next => setArchived.mutate({ id: item.id, archived: next })
                          : undefined
                      }
                    />
                  ))}
                </div>
              </section>
            ))}
          </div>
        )}
      </div>

      {detail && <FactorDetailModal item={detail} onClose={() => setDetail(null)} onInspect={onInspect} onEdit={onEdit} />}
    </div>
  )
}

/** 因子卡片: 分组网格的单个因子 — 公式完整换行展示 (旧表格列被截断),
 *  点击卡片开详情弹窗, 悬停直达 去检验/编辑。 */
function FactorCard({
  item,
  onOpen,
  onInspect,
  onEdit,
  onSetArchived,
}: {
  item: FactorLibraryItem
  onOpen: (item: FactorLibraryItem) => void
  onInspect: (factorId: string) => void
  onEdit?: (factorId: string) => void
  /** 归档/恢复回调; 档案库视图给恢复, 因子库详情里给归档 (undefined 时隐藏) */
  onSetArchived?: (archived: boolean) => void
}) {
  const assetLabel = item.asset_types.includes('stock') && item.asset_types.includes('etf')
    ? '股票/ETF'
    : item.asset_types.join('/')
  return (
    <div
      onClick={() => onOpen(item)}
      title="点击查看完整详情"
      className="group flex cursor-pointer flex-col gap-2 rounded-card border border-border bg-base/40 p-3 transition-colors duration-150 ease-smooth hover:border-accent/40 hover:bg-elevated/30"
    >
      <div className="flex min-w-0 flex-wrap items-center gap-1.5">
        <span className="truncate text-xs font-medium text-foreground">{item.label}</span>
        <span className={`inline-flex shrink-0 rounded-btn px-1.5 py-0.5 text-[10px] font-medium ${KIND_META[item.kind].cls}`}>
          {KIND_META[item.kind].label}
        </span>
        {item.archived ? (
          <span className="inline-flex shrink-0 rounded-btn bg-muted/15 px-1.5 py-0.5 text-[10px] font-medium text-muted">已归档</span>
        ) : (
          <span className={`inline-flex shrink-0 rounded-btn px-1.5 py-0.5 text-[10px] font-medium ${statusOf(item).cls}`}>
            {statusOf(item).label}
          </span>
        )}
        {item.pit && (
          <span className="shrink-0 text-[10px] text-amber-500" title="点时数据: 仅使用公告日不晚于当日的财务数据">点时</span>
        )}
      </div>
      <div className="font-mono text-[10px] text-muted">{item.id}</div>
      {item.kind === 'alpha101' ? (
        <p className="break-all text-[11px] leading-relaxed text-secondary">{item.description || item.formula}</p>
      ) : (
        <p className="break-all font-mono text-[11px] leading-relaxed text-secondary">{item.formula}</p>
      )}
      <div className="mt-auto flex items-center justify-between gap-2 border-t border-border/50 pt-2">
        <span className="min-w-0 truncate text-[10px] text-muted" title={`预热: ${item.warmup_bars > 1 ? `${item.warmup_bars} 个交易日` : '无需滚动窗口'} · 适用: ${assetLabel}`}>
          {item.warmup_bars > 1 ? `预热 ${item.warmup_bars} 日` : '无预热'} · {assetLabel}
        </span>
        <div className="flex shrink-0 items-center gap-0.5">
          {item.kind === 'custom' && onEdit && !item.archived && (
            <button
              type="button"
              onClick={event => { event.stopPropagation(); onEdit(item.id) }}
              className="rounded-btn px-2 py-1 text-[10px] text-secondary opacity-0 transition-opacity duration-150 ease-smooth hover:bg-elevated hover:text-foreground focus-visible:opacity-100 group-hover:opacity-100"
              title="在编辑器中打开该公式"
            >
              编辑
            </button>
          )}
          {onSetArchived && (
            <button
              type="button"
              onClick={event => { event.stopPropagation(); onSetArchived(!item.archived) }}
              className="inline-flex items-center gap-0.5 rounded-btn px-2 py-1 text-[10px] text-secondary transition-colors hover:bg-warning/10 hover:text-warning"
              title={item.archived ? '恢复到因子库 (归档可逆, 不影响计算)' : '归档到档案库 (可恢复, 不删除因子)'}
            >
              {item.archived ? <><ArchiveRestore className="h-3 w-3" />恢复</> : <><Archive className="h-3 w-3" />归档</>}
            </button>
          )}
          <button
            type="button"
            onClick={event => { event.stopPropagation(); onInspect(item.id) }}
            className="inline-flex items-center gap-0.5 rounded-btn px-2 py-1 text-[10px] text-accent transition-colors hover:bg-accent/10"
            title={item.kind === 'alpha101' ? '去检验该 α101 因子（切到发现页 α101 视图）' : '去检验该因子（切到发现页并只选它）'}
          >
            去检验 <ArrowRight className="h-3 w-3" />
          </button>
        </div>
      </div>
    </div>
  )
}

function FactorDetailModal({
  item,
  onClose,
  onInspect,
  onEdit,
}: {
  item: FactorLibraryItem
  onClose: () => void
  onInspect: (factorId: string) => void
  onEdit?: (factorId: string) => void
}) {
  const queryClient = useQueryClient()
  const setStatus = useMutation({
    mutationFn: (status: 'draft' | 'active' | 'watch' | 'retired') => api.factorSetStatus(item.id, status),
    onSuccess: data => {
      toast(`${item.label} 状态已更新为 ${data.status}`, 'success')
      void queryClient.invalidateQueries({ queryKey: ['factors-library'] })
      onClose()
    },
    onError: (error: Error) => toast(`状态更新失败 · ${error.message}`, 'error'),
  })
  const setArchived = useMutation({
    mutationFn: (archived: boolean) => api.factorArchive(item.id, archived),
    onSuccess: (_data, archived) => {
      toast(archived ? `${item.label} 已归档，可在档案库恢复` : `${item.label} 已恢复到因子库`, 'success')
      void refreshResourceQueries(queryClient)
      onClose()
    },
    onError: (error: Error) => toast(`操作失败 · ${error.message}`, 'error'),
  })
  const isDynamic = item.kind === 'custom' || item.kind === 'composite'
  const [groupDraft, setGroupDraft] = useState(item.group)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [blockedRefs, setBlockedRefs] = useState<string[] | null>(null)
  const [generateOpen, setGenerateOpen] = useState(false)
  const [screenOpen, setScreenOpen] = useState(false)
  const removeFactor = useMutation({
    mutationFn: (force: boolean) => api.factorDelete(item.id, force),
    onSuccess: data => {
      const refs = data.removed_references ?? []
      toast(
        refs.length > 0
          ? `${item.label} 已强制删除 · ${refs.length} 处引用需手动调整 (${refs.join('、')})`
          : `${item.label} 已删除`,
        'success',
      )
      void queryClient.invalidateQueries({ queryKey: ['factors-library'] })
      onClose()
    },
    onError: (error: Error) => {
      // 409 时 detail 为 {message, references} → request() 已 stringify 成 JSON 文本
      try {
        const parsed = JSON.parse(error.message) as { references?: string[] }
        if (Array.isArray(parsed.references) && parsed.references.length > 0) {
          setBlockedRefs(parsed.references)
          return
        }
      } catch { /* 非 JSON 报错, 走通用提示 */ }
      toast(`删除失败 · ${error.message}`, 'error')
    },
  })
  const setGroup = useMutation({
    mutationFn: () => api.factorSetGroup(item.id, groupDraft.trim()),
    onSuccess: data => {
      toast(`${item.label} 分组已改为 ${data.group}`, 'success')
      void queryClient.invalidateQueries({ queryKey: ['factors-library'] })
      onClose()
    },
    onError: (error: Error) => toast(`分组修改失败 · ${error.message}`, 'error'),
  })
  const rows: [string, string][] = [
    ['标识', item.id],
    ['名称', item.label],
    ['分组', item.group],
    ['类型', KIND_META[item.kind].label],
    ['公式', item.formula],
    ['版本', `v${item.version}`],
    ['预热', item.warmup_bars > 1 ? `${item.warmup_bars} 个交易日` : '无需滚动窗口'],
    ['点时数据', item.pit ? '是（按公告日口径，不泄露未公告数据）' : '否'],
    ['适用资产', item.asset_types.join(' / ')],
    ['跨标的可比', item.scale_free ? '是（可直接截面排序）' : '否（原值受价格尺度影响）'],
    ['依赖列', item.dependencies.length > 0 ? item.dependencies.join(', ') : '已物化列'],
    ...(item.kind === 'alpha101'
      ? [
          ['简介', item.description || '—'] as [string, string],
          ['行业中性化', item.needs_industry ? '是（面板需含 industry 列，否则跳过计算）' : '否'] as [string, string],
        ]
      : []),
  ]
  return (
    <Modal
      onClose={onClose}
      labelledBy="factor-detail-title"
      panelClassName="flex max-h-[86vh] w-[92vw] max-w-lg flex-col overflow-hidden border border-border bg-surface shadow-xl rounded-card"
    >
      <div className="flex items-start justify-between gap-3 border-b border-border px-4 py-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <FlaskConical className="h-4 w-4 shrink-0 text-accent" />
            <span id="factor-detail-title" className="truncate text-sm font-semibold text-foreground">{item.label}</span>
            <span className={`inline-flex shrink-0 rounded-btn px-1.5 py-0.5 text-[10px] font-medium ${KIND_META[item.kind].cls}`}>
              {KIND_META[item.kind].label}
            </span>
            {item.archived ? (
              <span className="inline-flex shrink-0 rounded-btn bg-muted/15 px-1.5 py-0.5 text-[10px] font-medium text-muted">已归档</span>
            ) : (
              <span className={`inline-flex shrink-0 rounded-btn px-1.5 py-0.5 text-[10px] font-medium ${statusOf(item).cls}`}>
                {statusOf(item).label}
              </span>
            )}
          </div>
          <div className="mt-1 font-mono text-[11px] text-muted">{item.id}</div>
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
      <div className="min-h-0 flex-1 overflow-y-auto px-4 py-3">
        <dl className="space-y-2">
          {rows.map(([key, value]) => (
            <div key={key} className="flex items-start gap-3 text-xs">
              <dt className="w-20 shrink-0 text-muted">{key}</dt>
              <dd className="min-w-0 flex-1 break-words text-secondary">{value}</dd>
            </div>
          ))}
        </dl>
        {isDynamic && (
          <div className="mt-4 rounded-btn border border-border bg-base/40 p-3">
            <div className="text-[11px] font-medium text-secondary">管理</div>
            <div className="mt-2 flex items-center gap-1.5">
              <span className="w-10 shrink-0 text-[11px] text-muted" title="仅自定义/复合因子可改; 内置因子分组固定">分组</span>
              <input
                type="text"
                value={groupDraft}
                maxLength={24}
                onChange={event => setGroupDraft(event.target.value)}
                className="h-6 w-36 rounded-input border border-border bg-base/60 px-1.5 text-xs text-foreground focus:border-accent focus:outline-none"
                aria-label="修改分组"
              />
              <button
                type="button"
                onClick={() => setGroup.mutate()}
                disabled={setGroup.isPending || !groupDraft.trim() || groupDraft.trim() === item.group}
                className="rounded-btn border border-border px-2 py-0.5 text-[10px] text-secondary transition-colors hover:border-accent/40 hover:text-accent disabled:opacity-40"
              >
                {setGroup.isPending ? '保存中…' : '保存'}
              </button>
            </div>
            <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
              <span className="w-10 shrink-0 text-[11px] text-muted">状态</span>
              {(['active', 'watch', 'draft', 'retired'] as const).map(statusKey => (
                <button
                  key={statusKey}
                  type="button"
                  onClick={() => setStatus.mutate(statusKey)}
                  disabled={setStatus.isPending}
                  className={`rounded-btn border px-2 py-0.5 text-[10px] transition-colors disabled:opacity-40 ${(item.status ?? '') === statusKey
                    ? 'border-accent/60 bg-accent/10 font-medium text-accent'
                    : 'border-border text-secondary hover:border-accent/40 hover:text-accent'
                  }`}
                >
                  {statusKey === 'active' ? '激活' : statusKey === 'watch' ? '观察' : statusKey === 'retired' ? '退役' : '回草稿'}
                </button>
              ))}
              <span className="text-[10px] text-muted" title="生命周期语义">编辑公式后自动回草稿</span>
            </div>
            <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
              <span className="w-10 shrink-0 text-[11px] text-muted">归档</span>
              <button
                type="button"
                onClick={() => setArchived.mutate(!item.archived)}
                disabled={setArchived.isPending}
                className={`inline-flex items-center gap-1 rounded-btn border px-2 py-0.5 text-[10px] transition-colors disabled:opacity-40 ${item.archived
                  ? 'border-accent/60 bg-accent/10 font-medium text-accent'
                  : 'border-border text-secondary hover:border-warning/40 hover:text-warning'
                }`}
                title="归档可逆: 收进档案库, 不删除定义、不影响引用它的策略与评分列"
              >
                {item.archived ? <><ArchiveRestore className="h-3 w-3" />恢复到因子库</> : <><Archive className="h-3 w-3" />归档到档案库</>}
              </button>
              {item.archived && <span className="text-[10px] text-muted">已归档 · 仍在参与计算, 引用方不受影响</span>}
            </div>
          </div>
        )}
        <div className="mt-4 rounded-btn border border-border bg-base/40 px-3 py-2 text-[11px] leading-relaxed text-muted">
          方向说明：因子方向不预填，以最近一次检验的 IC 符号为准（IC 为正 = 值大看多）。到「发现」页运行后可查看。
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-2 border-t border-border px-4 py-3">
        <button
          type="button"
          onClick={() => setGenerateOpen(true)}
          disabled={item.kind === 'alpha101'}
          className="inline-flex items-center gap-1 rounded-btn border border-accent/40 px-2.5 py-1.5 text-[11px] font-medium text-accent transition-colors hover:bg-accent/10 disabled:cursor-not-allowed disabled:opacity-40 disabled:hover:bg-transparent"
          title={item.kind === 'alpha101' ? 'α101 因子由独立引擎计算，暂不支持生成策略' : '按该因子生成单因子排名策略, 保存到自定义策略后可直接回测'}
        >
          <Sparkles className="h-3 w-3" />
          生成策略
        </button>
        {item.kind === 'custom' && onEdit && (
          <button
            type="button"
            onClick={() => { onClose(); onEdit(item.id) }}
            className="inline-flex items-center gap-1 rounded-btn border border-accent/40 px-2.5 py-1.5 text-[11px] font-medium text-accent transition-colors hover:bg-accent/10"
            title="在编辑器中打开该公式, 修改后保存为新版本"
          >
            <PenLine className="h-3 w-3" />
            编辑公式
          </button>
        )}
        {isDynamic && (
          confirmDelete ? (
            <>
              <button
                type="button"
                onClick={() => removeFactor.mutate(false)}
                disabled={removeFactor.isPending}
                className="inline-flex shrink-0 items-center gap-1 rounded-btn bg-danger px-2.5 py-1.5 text-[11px] font-medium text-white transition-colors hover:bg-danger/90 disabled:opacity-40"
              >
                {removeFactor.isPending ? '删除中…' : '确认删除'}
              </button>
              <button
                type="button"
                onClick={() => { setConfirmDelete(false); setBlockedRefs(null) }}
                className="inline-flex shrink-0 items-center rounded-btn border border-border px-2.5 py-1.5 text-[11px] text-secondary transition-colors hover:text-foreground"
              >
                取消
              </button>
            </>
          ) : (
            <button
              type="button"
              onClick={() => setConfirmDelete(true)}
              className="inline-flex shrink-0 items-center gap-1 rounded-btn border border-danger/40 px-2.5 py-1.5 text-[11px] font-medium text-danger transition-colors hover:bg-danger/10"
              title="删除该自定义/复合因子; 被策略或复合因子引用时需强制删除"
            >
              <Trash2 className="h-3 w-3" />
              删除
            </button>
          )
        )}
        {item.kind === 'alpha101' && (
          <button
            type="button"
            onClick={() => setScreenOpen(true)}
            className="inline-flex items-center gap-1 rounded-btn border border-accent/40 bg-accent/10 px-2.5 py-1.5 text-[11px] font-medium text-accent transition-colors hover:bg-accent/20"
            title="按该 α101 因子在最新截面上的取值, 筛出最适配的个股"
          >
            <Filter className="h-3 w-3" />
            筛适配个股
          </button>
        )}
        <button
          type="button"
          onClick={() => { onClose(); onInspect(item.id) }}
          className="ml-auto inline-flex shrink-0 items-center gap-1 rounded-btn bg-accent px-2.5 py-1.5 text-[11px] font-medium text-white transition-colors hover:bg-accent/90"
          title={item.kind === 'alpha101' ? '到发现页 α101 视图对该因子跑 IC 检验' : '到发现页对该因子跑批量检验'}
        >
          检验此因子 <ArrowRight className="h-3 w-3" />
        </button>
        {blockedRefs && (
          <div className="w-full rounded-btn border border-danger/40 bg-danger/10 px-3 py-2 text-[11px] leading-relaxed text-danger">
            <div className="font-medium">该因子仍被以下对象引用，删除后相关策略/复合因子将无法计算：</div>
            <div className="mt-1 font-mono text-[10px] break-all text-danger/90">{blockedRefs.join('、')}</div>
            <div className="mt-2 flex items-center gap-2">
              <button
                type="button"
                onClick={() => removeFactor.mutate(true)}
                disabled={removeFactor.isPending}
                className="rounded-btn bg-danger px-2.5 py-1 text-[11px] font-medium text-white transition-colors hover:bg-danger/90 disabled:opacity-40"
              >
                {removeFactor.isPending ? '删除中…' : '仍要强制删除'}
              </button>
              <button
                type="button"
                onClick={() => setBlockedRefs(null)}
                className="text-[11px] text-secondary underline-offset-2 transition-colors hover:text-foreground hover:underline"
              >
                收起
              </button>
            </div>
          </div>
        )}
      </div>
      {generateOpen && (
        <GenerateFactorStrategyDialog item={item} onClose={() => setGenerateOpen(false)} />
      )}
      {screenOpen && item.kind === 'alpha101' && (
        <Alpha101ScreenDialog item={item} onClose={() => setScreenOpen(false)} />
      )}
    </Modal>
  )
}

function Alpha101ScreenDialog({ item, onClose }: { item: FactorLibraryItem; onClose: () => void }) {
  const numericId = Number(item.id.replace(/^alpha101_/, ''))
  const [direction, setDirection] = useState<1 | -1>(1)
  const [topK, setTopK] = useState(50)

  const screen = useQuery({
    queryKey: ['alpha101-screen', numericId, direction, topK],
    queryFn: () => api.factorRankAlpha101Screen(numericId, direction, topK),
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
              {item.label} · 适配个股
            </span>
          </div>
          <div className="mt-1 line-clamp-2 text-[11px] text-muted">{item.description || item.formula}</div>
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
