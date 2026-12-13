/** 量化投研排名跟单扩展专用端点和查询键；原模拟仓继续复用 lib/api 与 QK.paper*。 */
import { ApiError } from '@/lib/api'

export interface RankRiskConfig {
  drawdown_threshold: number
  max_single: number
  max_sector: number
  stop_loss_pct: number
  take_profit_pct: number
  trail_pct: number
  max_position_ratio: number
}

export interface RankSource {
  preset?: string
  top_k?: number
  max_daily_trades?: number
  max_exposure_pct?: number
  label?: string
  drawdown_threshold?: number
  max_single?: number
  max_sector?: number
  stop_loss_pct?: number
  take_profit_pct?: number
  trail_pct?: number
  max_position_ratio?: number
}

export interface RankSnapshot {
  kind: string
  preset: string
  weights: Record<string, number>
  top_k: number
  max_daily_trades: number
  max_exposure_pct: number
  name: string
  source: string
  fees: { commission_pct: number; stamp_tax_pct: number; slippage_bps: number }
  initial_capital: number
  risk?: RankRiskConfig
}

export interface RankPreview {
  snapshot: RankSnapshot
  revision: string
  differences: string[]
}

export interface RankBinding extends RankPreview {
  enabled: boolean
  status: 'waiting' | 'running' | 'paused' | 'blocked'
  message: string
  last_bar: string | null
  checked_at?: string
  events: Array<{ at: string; symbol: string; side: string; reason: string; message: string; order_id?: string }>
}

export const rankListKey = ['custom', 'rank-execution', 'bindings'] as const

export const rankKey = (account: string) => ['custom', 'rank-execution', 'state', account] as const

async function request<T>(account: string, endpoint: string, method = 'GET', body?: unknown): Promise<T> {
  const controller = new AbortController()
  const timeout = window.setTimeout(() => controller.abort(), 30_000)
  try {
    const response = await fetch(`/api/custom/rank-execution/${endpoint}?account=${encodeURIComponent(account)}`, {
      method, headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body), signal: controller.signal,
    })
    const payload = await response.json().catch(() => null)
    if (!response.ok) {
      const detail = payload?.detail
      const message = typeof detail === 'string' ? detail : Array.isArray(detail) ? detail.map(v => v.msg).join('；') : `排名跟单请求失败 (${response.status})`
      throw new ApiError(response.status === 401 ? `未登录 (401)：${message}` : message, response.status)
    }
    return payload as T
  } catch (error) {
    if (controller.signal.aborted) throw new Error('排名跟单请求超时，请稍后刷新状态核对结果')
    throw error
  } finally {
    window.clearTimeout(timeout)
  }
}

export const rankApi = {
  list: () => request<{ bindings: Array<{ account: string; name: string; enabled: boolean; status: string; message: string }> }>('default', 'bindings'),
  state: (account: string) => request<{ binding: RankBinding | null }>(account, 'state'),
  preview: (account: string, source: RankSource) => request<RankPreview>(account, 'preview', 'POST', source),
  bind: (account: string, source: RankSource, revision: string, disableLegacy: boolean) =>
    request<{ binding: RankBinding }>(account, 'binding', 'PUT', { source, revision, disable_legacy: disableLegacy }),
  enabled: (account: string, enabled: boolean) => request<{ binding: RankBinding }>(account, 'enabled', 'POST', { enabled }),
}
