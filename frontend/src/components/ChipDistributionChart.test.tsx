// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const chart = vi.hoisted(() => ({
  setOption: vi.fn(),
  resize: vi.fn(),
  dispose: vi.fn(),
}))

vi.mock('echarts', () => ({ init: () => chart }))

vi.mock('@tanstack/react-query', () => ({
  useQuery: () => ({
    data: {
      symbol: '000001.SZ',
      name: '平安银行',
      as_of: '2026-12-13',
      lookback_days: 210,
      buckets: 3,
      last_price: 10,
      price_low: 8,
      price_high: 12,
      prices: [9, 10, 11],
      ratios: [0.3, 0.4, 0.3],
      profit_ratio: 0.6,
      avg_cost: 10.2,
      cost_70: [9.5, 10.8],
      cost_90: [9, 11.2],
      concentration: 0.18,
    },
    isLoading: false,
    isError: false,
  }),
}))

vi.mock('@/lib/theme', () => ({
  useTheme: () => 'dark',
  chartTheme: () => ({
    text: '#A1A1AA',
    textStrong: '#E4E4E7',
    grid: 'rgba(255,255,255,0.06)',
    border: '#27272A',
    crosshair: '',
    crosshairLabelBg: '',
    tooltipBg: '',
    tooltipBorder: '',
    tooltipText: '#E4E4E7',
    infoBarBg: '',
    zoomFill: '',
    fillSubtle: 'rgba(255,255,255,0.04)',
  }),
}))

import { ChipDistributionChart } from './ChipDistributionChart'

let host: HTMLDivElement
let root: ReturnType<typeof createRoot>

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  chart.setOption.mockClear()
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.unstubAllGlobals()
})

it('渲染统计信息条: 获利比例 / 平均成本 / 成本区间 / 集中度 / 统计周期', async () => {
  await act(async () => root.render(<ChipDistributionChart symbol="000001.SZ" height={420} />))
  const text = host.textContent ?? ''
  expect(text).toContain('获利比例')
  expect(text).toContain('60.00%')
  expect(text).toContain('平均成本')
  expect(text).toContain('10.20')
  expect(text).toContain('70% 成本区间')
  expect(text).toContain('90% 成本区间')
  expect(text).toContain('筹码集中度')
  expect(text).toContain('统计周期')
  expect(text).toContain('210 交易日')
  expect(text).toContain('获利盘')
  expect(text).toContain('套牢盘')
})

it('setOption 生成筹码峰 (custom) + 参考线 (scatter markLine)', async () => {
  await act(async () => root.render(<ChipDistributionChart symbol="000001.SZ" height={420} />))
  expect(chart.setOption).toHaveBeenCalled()
  const option = chart.setOption.mock.calls.at(-1)![0] as any
  const series = option.series
  expect(series).toHaveLength(2)
  expect(series[0].type).toBe('custom')
  expect(series[0].data).toHaveLength(3)
  expect(series[1].type).toBe('scatter')

  const markLineNames = series[1].markLine.data.map((m: any) => m.name)
  expect(markLineNames).toContain('现价')
  expect(markLineNames).toContain('平均成本')

  // 获利盘(≤现价)红 / 套牢盘(>现价)绿
  const colors = series[0].data.map((d: any) => d.itemStyle.color)
  expect(colors).toEqual(['#C74040', '#C74040', '#2D9B65'])
})
