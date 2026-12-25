import { useEffect, useMemo, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useSearchParams } from 'react-router-dom'
import { AlertTriangle, GitBranch, Layers, Loader2, Target, TriangleAlert } from 'lucide-react'
import { PageHeader } from '@/components/PageHeader'
import { EmptyState } from '@/components/EmptyState'
import { StockFinancialSearch } from '@/components/financials/StockFinancialSearch'
import {
  EChartsCandlestick,
  type ChanChartOverlay,
  type ChartNestedBand,
  type ChartMarker,
  type OHLC,
} from '@/components/EChartsCandlestick'
import { api, type ChanLevel, type ChanNestedNode } from '@/lib/api'
import { QK } from '@/lib/queryKeys'

/** 日历日 ≈ 交易日 × 1.45 —— 后端按交易日裁剪, 前端按日历日取窗口, 这里留一点缓冲 */
const CALENDAR_PER_TRADING_DAY = 1.5

/** 日线缠论结构的计算样本 (与后端 ANALYSIS_DAYS 一致); 下方「周期」只是显示范围 */
const ANALYSIS_DAYS = 750

const DAY_OPTIONS = [
  { value: 120, label: '120 日' },
  { value: 250, label: '250 日' },
  { value: 500, label: '500 日' },
]

const LEVEL_OPTIONS: { value: ChanLevel; label: string }[] = [
  { value: '1M', label: '月线' },
  { value: '1w', label: '周线' },
  { value: '1d', label: '日线' },
]

const LEVEL_LABEL: Record<ChanLevel, string> = { '1M': '月线', '1w': '周线', '1d': '日线' }

/** 周线 / 月线的蜡烛: 全部历史 (从 1990 年起取日 K) */
const FULL_HISTORY_START = '1990-01-01'

/** ISO 周键 (年*100+周), 与后端 polars dt.iso_year/dt.week 同口径 */
function isoWeekKey(iso: string): number {
  const d = new Date(`${iso}T00:00:00Z`)
  const day = (d.getUTCDay() + 6) % 7 // 周一 = 0
  d.setUTCDate(d.getUTCDate() - day + 3) // 本周周四决定所属 ISO 年
  const year = d.getUTCFullYear()
  const jan4 = new Date(Date.UTC(year, 0, 4))
  const week = 1 + Math.round(((d.getTime() - jan4.getTime()) / 86_400_000 - 3 + ((jan4.getUTCDay() + 6) % 7)) / 7)
  return year * 100 + week
}

/**
 * 日 K 合成周线 / 月线蜡烛 (与后端 resample_bars 同口径):
 * 开 = 首日开, 高 = 最高, 低 = 最低, 收 = 末日收, 量 = 求和, 日期 = 周期最后一个交易日。
 */
function resampleOhlc(rows: OHLC[], level: ChanLevel): OHLC[] {
  if (level === '1d') return rows
  const keyOf = (date: string) =>
    level === '1w' ? isoWeekKey(date) : Number(date.slice(0, 4)) * 100 + Number(date.slice(5, 7))
  const out: OHLC[] = []
  let key: number | null = null
  for (const row of rows) {
    const k = keyOf(row.date)
    const last = out[out.length - 1]
    if (k !== key || !last) {
      out.push({ ...row })
      key = k
    } else {
      last.date = row.date
      last.high = Math.max(last.high, row.high)
      last.low = Math.min(last.low, row.low)
      last.close = row.close
      last.volume = (last.volume ?? 0) + (row.volume ?? 0)
    }
  }
  return out
}

const LEVEL_TIER: Record<ChanLevel, number> = { '1M': 0, '1w': 1, '1d': 2 }

/** 区间套节点的一句话标签: 「周·趋势底背」 */
function nestedLabel(n: ChanNestedNode): string {
  const lv = LEVEL_LABEL[n.level].slice(0, 1)
  const scope = n.scope === 'trend' ? '趋势' : '盘整'
  return `${lv}·${scope}${n.direction === 'down' ? '底' : '顶'}背`
}

/** 展开链条为色带 (只取与当前图有交集的), 父节点先于子节点 —— 月线最淡在底层 */
function flattenBands(nodes: ChanNestedNode[], from: string | undefined): ChartNestedBand[] {
  const out: ChartNestedBand[] = []
  const walk = (n: ChanNestedNode) => {
    if (!from || n.end_date >= from) {
      out.push({
        startDate: from && n.start_date < from ? from : n.start_date,
        endDate: n.end_date,
        tier: LEVEL_TIER[n.level],
        label: nestedLabel(n),
      })
    }
    n.children.forEach(walk)
  }
  nodes.forEach(walk)
  return out
}

/**
 * 把起点在图左沿 ``from`` 之前的笔截到左沿: 左沿价格按日历时间在笔上线性插值,
 * 截断后的线与完整笔重合。终点在左沿之前的笔丢弃。
 */
function clipStroke(
  s: { start_date: string; start_price: number; end_date: string; end_price: number; direction: 'up' | 'down'; confirmed?: boolean },
  from: string | undefined,
) {
  if (from && s.end_date < from) return null
  const clipped = !!from && s.start_date < from
  let startPrice = s.start_price
  if (clipped) {
    const t0 = Date.parse(s.start_date)
    const t1 = Date.parse(s.end_date)
    const r = t1 > t0 ? (Date.parse(from!) - t0) / (t1 - t0) : 1
    startPrice = s.start_price + (s.end_price - s.start_price) * r
  }
  return {
    startDate: clipped ? from! : s.start_date,
    startPrice,
    endDate: s.end_date,
    endPrice: s.end_price,
    direction: s.direction,
    confirmed: s.confirmed,
  }
}

/** 图上可单独开关的结构图层 (选择会记在浏览器里, 下次打开沿用) */
const LAYER_OPTIONS = [
  { key: 'strokes', label: '笔' },
  { key: 'segments', label: '线段' },
  { key: 'pivots', label: '笔中枢' },
  { key: 'segmentPivots', label: '段中枢' },
] as const

type LayerKey = (typeof LAYER_OPTIONS)[number]['key']
type Layers = Record<LayerKey, boolean>

const LAYERS_STORAGE_KEY = 'chan.layers'
const DEFAULT_LAYERS: Layers = { strokes: true, segments: true, pivots: true, segmentPivots: true }

function loadLayers(): Layers {
  try {
    const raw = window.localStorage.getItem(LAYERS_STORAGE_KEY)
    if (!raw) return DEFAULT_LAYERS
    const saved = JSON.parse(raw) as Partial<Layers>
    return { ...DEFAULT_LAYERS, ...saved }
  } catch {
    return DEFAULT_LAYERS
  }
}

const PRICE_MODE_OPTIONS = [
  { value: 'qfq', label: '前复权' },
  { value: 'raw', label: '原始价' },
  { value: 'hfq', label: '后复权' },
] as const

type PriceMode = (typeof PRICE_MODE_OPTIONS)[number]['value']

const TREND_LABEL: Record<string, string> = {
  up: '上涨',
  down: '下跌',
  oscillation: '盘整',
}

const TREND_COLOR: Record<string, string> = {
  up: 'text-[#C74040]',
  down: 'text-[#2D9B65]',
  oscillation: 'text-sky-300',
}

function fmtNum(value: number | undefined | null, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return '—'
  return value.toFixed(digits)
}

/**
 * 买卖点文字错位排版的价格乘数 (通达信口径)。
 *
 * 买点在 K 线下方、卖点在 K 线上方, 级别越高离 K 线越近 ——
 * 这样一买/二买/三买(及镜像)同时出现时文字不会叠在一起。
 */
const SIGNAL_PRICE_RATIO: Record<string, number> = {
  b1: 0.975,
  b2: 0.985,
  b3: 0.995,
  s1: 1.025,
  s2: 1.015,
  s3: 1.005,
  // 结构一买/一卖 (czsc 口径) 与趋势一买/一卖可能落在同一根 K 线, 再往外错开一档
  b1s: 0.965,
  s1s: 1.035,
}

/**
 * 缠论结构分析页 (后端扩展 chan.analysis)。
 *
 * 图上叠加: 笔(细线) / 线段(粗线) / 中枢(紫色矩形) / 买卖点(箭头)。
 * 价格口径由后端按所选 price_mode 统一计算 —— 图上叠加线的价格与
 * 结构对象价格同源, 不在前端二次复权。
 */
export function ChanPage() {
  // 支持从选股页带 ?symbol=xxx 进来 (选股结果点回详情)
  const [searchParams] = useSearchParams()
  const urlSymbol = searchParams.get('symbol') ?? ''
  const [symbol, setSymbol] = useState(urlSymbol)
  const [name, setName] = useState('')
  const [days, setDays] = useState(250)
  const [priceMode, setPriceMode] = useState<PriceMode>('qfq')
  const [level, setLevel] = useState<ChanLevel>('1d')
  const [layers, setLayers] = useState<Layers>(loadLayers)
  const toggleLayer = (key: LayerKey) =>
    setLayers(prev => {
      const next = { ...prev, [key]: !prev[key] }
      try { window.localStorage.setItem(LAYERS_STORAGE_KEY, JSON.stringify(next)) } catch { /* 隐私模式等写不进去时只在本次生效 */ }
      return next
    })
  const isDaily = level === '1d'
  // 区间套开关: 只在日线级别可用 (色带、高级别笔叠加在日线图上)
  const [nestedOn, setNestedOn] = useState(false)
  const showNested = nestedOn && isDaily
  // 区间套呈现方式: overlay = 日线图叠加; linked = 周线图 + 日线图上下联动
  const [nestedView, setNestedView] = useState<'overlay' | 'linked'>('overlay')
  const linked = showNested && nestedView === 'linked'
  // 联动的可见日期区间: 任一张图缩放 / 平移后写入, 另一张图据此对齐
  const [linkRange, setLinkRange] = useState<{ start: string; end: string; from: 'week' | 'day' } | null>(null)
  useEffect(() => { setLinkRange(null) }, [symbol, days, priceMode, linked])

  // URL 变化 (从选股页跳转) 时同步标的
  useEffect(() => {
    if (urlSymbol && urlSymbol !== symbol) {
      setSymbol(urlSymbol)
      setName('')
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [urlSymbol])

  // 日线: 最近 N 日; 周线 / 月线: 全部历史 (结构也按全部历史合成)
  const kline = useQuery({
    queryKey: isDaily ? QK.chanKline(symbol, ANALYSIS_DAYS) : QK.chanKlineFull(symbol),
    queryFn: () =>
      isDaily
        ? api.klineDaily(symbol, Math.ceil(ANALYSIS_DAYS * CALENDAR_PER_TRADING_DAY) + 30)
        : api.klineDaily(symbol, 120, {
            start: FULL_HISTORY_START,
            end: new Date().toISOString().slice(0, 10),
          }),
    enabled: !!symbol,
    staleTime: 60_000,
  })

  const chan = useQuery({
    // 结构只按 750 日计算, 与显示范围无关 → 缓存键不含 days, 切换显示范围不重新请求
    queryKey: QK.chanStructure(symbol, ANALYSIS_DAYS, priceMode, undefined, level),
    queryFn: () =>
      api.chanStructure(symbol, ANALYSIS_DAYS, priceMode, undefined, 'structure,signals,divergences', level),
    enabled: !!symbol,
    staleTime: 60_000,
    retry: false,
  })

  const nested = useQuery({
    queryKey: QK.chanNested(symbol, ANALYSIS_DAYS, priceMode),
    queryFn: () => api.chanNested(symbol, ANALYSIS_DAYS, priceMode),
    enabled: !!symbol && showNested,
    staleTime: 60_000,
    retry: false,
  })

  // 显示范围起点: 全市场最近 days 个交易日的第一天 (结构仍按 750 日计算)。
  // 后端只给出 days=750 时的 view_from, 这里按结构日期本地推: 该标的停牌日不在 dates 里,
  // 与旧版「全市场最近 N 日」口径的差别只在停牌股, 可忽略。
  const viewFrom: string | undefined = useMemo(() => {
    if (!isDaily) return undefined
    const ds = chan.data?.dates
    if (!ds?.length) return undefined
    return ds[Math.max(0, ds.length - days)]
  }, [chan.data, days, isDaily])

  // 图表初始只显示所选范围 (数据仍是完整 750 日, 往左拖动可看到更早的结构)
  const lastDate = chan.data?.dates?.at(-1)
  const displayRange = useMemo(
    () => (viewFrom && lastDate ? { start: viewFrom, end: lastDate } : null),
    [viewFrom, lastDate],
  )

  const ohlc: OHLC[] = useMemo(() => {
    // 周线 / 月线: 先用前复权日 K 合成周期蜡烛, 再走与日线相同的口径换算
    const rows = resampleOhlc(
      (kline.data?.rows ?? []).map(r => ({
        date: r.date, open: r.open, high: r.high, low: r.low, close: r.close, volume: r.volume,
      })),
      level,
    )
    // 后端缠论按「交易日数」裁剪, 日 K 接口按「日历日」取窗口 → 两者区间略有出入。
    // 这里以缠论样本起点为准裁剪, 保证叠加层铺满整张图。
    const from = chan.data?.level === level ? chan.data?.dates?.[0] : undefined
    const picked = from ? rows.filter(row => row.date >= from) : rows
    // 日 K 接口固定返回前复权价; 结构按所选 price_mode 计算。原始价 / 后复权时
    // 用同日「结构收盘 / 前复权收盘」比例换算蜡烛 (同一交易日内复权是等比缩放),
    // 让蜡烛与笔、线段、中枢使用同一套价格; 结构里没有的日期不画, 避免错位。
    const modeClose = new Map<string, number>()
    if (priceMode !== 'qfq' && chan.data?.price_mode === priceMode) {
      chan.data.dates.forEach((d, i) => modeClose.set(d, chan.data!.closes[i]))
    }
    return picked.flatMap(row => {
      let k = 1
      if (priceMode !== 'qfq') {
        const target = modeClose.get(row.date)
        if (target == null || !row.close) return []
        k = target / row.close
      }
      return [{
        date: row.date,
        open: row.open * k,
        high: row.high * k,
        low: row.low * k,
        close: row.close * k,
        volume: row.volume,
      }]
    })
  }, [kline.data, chan.data, priceMode, level])

  // 叠加层用 useMemo 固化引用 —— 否则每次渲染都会触发 ECharts 全量 setOption
  const overlay: ChanChartOverlay | undefined = useMemo(() => {
    const data = chan.data
    if (!data) return undefined
    const nd = showNested ? nested.data : undefined
    const from = data.dates?.[0]
    // 联动视图: 周线笔画在上方周线图里, 日线图只叠色带
    const higherStrokes = nd && !linked
      ? (['1M', '1w'] as const).flatMap(lv =>
          (nd.higher_strokes[lv] ?? []).flatMap(s => clipStroke(s, from) ?? []),
        )
      : undefined
    return {
      higherStrokes,
      nestedBands: nd ? flattenBands(nd.chains, from) : undefined,
      strokes: (layers.strokes ? data.strokes ?? [] : []).map(s => ({
        startDate: s.start_date,
        startPrice: s.start_price,
        endDate: s.end_date,
        endPrice: s.end_price,
        direction: s.direction,
      })),
      segments: (layers.segments ? data.segments ?? [] : []).map(s => ({
        startDate: s.start_date,
        startPrice: s.start_price,
        endDate: s.end_date,
        endPrice: s.end_price,
        direction: s.direction,
        confirmed: s.confirmed,
      })),
      pivots: [
        ...(layers.pivots ? data.pivots ?? [] : []).map(p => ({
          startDate: p.start_date,
          endDate: p.end_date,
          zg: p.zg,
          zd: p.zd,
          direction: p.direction,
          nestedLevel: p.nested_level,
        })),
        // 段级中枢复用同一条绘制通路, 用 nestedLevel=1 走青色画法
        ...(layers.segmentPivots ? data.segment_pivots ?? [] : []).map(p => ({
          startDate: p.start_date,
          endDate: p.end_date,
          zg: p.zg,
          zd: p.zd,
          direction: p.direction,
          nestedLevel: 1,
        })),
      ],
      fractals: (data.fractals ?? []).map(f => ({
        date: f.date,
        price: f.price,
        kind: f.kind === 'top' ? 'top' : 'bottom',
      })),
      divergences: (data.divergences ?? [])
        .filter(d => d.diverged)
        .map(d => ({
          date: d.date,
          price: d.price,
          direction: d.direction,
          scope: d.scope,
          diverged: d.diverged,
        })),
      segmentDivergences: (data.segment_divergences ?? [])
        .filter(d => d.diverged)
        .map(d => ({
          date: d.date,
          price: d.price,
          direction: d.direction,
          scope: d.scope,
          diverged: d.diverged,
        })),
    }
  }, [chan.data, nested.data, showNested, linked, layers])

  // 买卖点文字错位排版 (通达信口径):
  //   买 一买 LOW×0.975 / 二买 ×0.985 / 三买 ×0.995
  //   卖 一卖 HIGH×1.025 / 二卖 ×1.015 / 三卖 ×1.005
  // 目的: 不同级别的买卖点落在不同高度, 文字不会互相压盖。
  const markers: ChartMarker[] = useMemo(() => {
    const ohlcByDate = new Map(ohlc.map(o => [o.date, o]))
    return (chan.data?.signals ?? []).map(sig => {
      const isBuy = sig.kind.startsWith('b')
      const ratio = SIGNAL_PRICE_RATIO[sig.kind] ?? (isBuy ? 0.98 : 1.02)
      const bar = ohlcByDate.get(sig.date)
      const base = isBuy ? (bar?.low ?? sig.price) : (bar?.high ?? sig.price)
      return {
        date: sig.date,
        kind: isBuy ? 'buy' : 'sell',
        label: sig.label,
        price: base * ratio,
      }
    })
  }, [chan.data, ohlc])

  const summary = chan.data?.summary
  // 右栏列表只列显示范围内的结构 (结构本身按 750 日计算; 中枢跨过起点也列出)
  const inView = (d: string) => !viewFrom || d >= viewFrom
  const signals = (chan.data?.signals ?? []).filter(x => inView(x.date))
  const pivots = (chan.data?.pivots ?? []).filter(p => inView(p.end_date))
  const segmentPivots = (chan.data?.segment_pivots ?? []).filter(p => inView(p.end_date))
  const strokes = chan.data?.strokes ?? []
  const divergences = (chan.data?.divergences ?? []).filter(d => d.diverged && inView(d.date))
  const segmentDivergences = (chan.data?.segment_divergences ?? []).filter(d => d.diverged && inView(d.date))

  const loading = !!symbol && (chan.isLoading || kline.isLoading)
  const errorText = chan.error instanceof Error ? chan.error.message : null

  return (
    <>
      <PageHeader
        title="缠论结构"
        subtitle={`${LEVEL_LABEL[level]}级别 · 包含处理 / 分型 / 成笔 / 线段 / 中枢 / 背驰 / 买卖点`}
        right={
          <div className="flex items-center gap-2 text-[10px] font-mono text-muted">
            {layers.strokes && (
              <>
                <span className="flex items-center gap-1"><i className="inline-block w-3 h-[2px] bg-[#C74040]" />上涨笔</span>
                <span className="flex items-center gap-1"><i className="inline-block w-3 h-[2px] bg-[#2D9B65]" />下跌笔</span>
              </>
            )}
            {layers.segments && <span className="flex items-center gap-1"><i className="inline-block w-3 h-[3px] bg-[#C74040]" />线段</span>}
            {layers.pivots && <span className="flex items-center gap-1"><i className="inline-block w-3 h-2 bg-violet-500/30 border border-violet-500/60" />中枢</span>}
            {layers.segmentPivots && <span className="flex items-center gap-1"><i className="inline-block w-3 h-2 bg-cyan-400/20 border border-cyan-400/60" />段中枢</span>}
            {(layers.pivots || layers.segmentPivots) && <span className="flex items-center gap-1"><i className="inline-block w-3 h-0 border-t border-dashed border-violet-500/70" />中轴</span>}
            <span className="flex items-center gap-1"><i className="inline-block w-2 h-2 rotate-45 bg-[#FACC15]" />背驰</span>
            <span className="flex items-center gap-1"><i className="inline-block w-2 h-2 rounded-full bg-[#FB923C]" />段背驰</span>
            {showNested && (
              <>
                <span className="flex items-center gap-1"><i className="inline-block w-3 h-[5px] bg-[#C74040]/30" />高级别笔</span>
                <span className="flex items-center gap-1"><i className="inline-block w-3 h-2 bg-[#FACC15]/20 border border-[#FACC15]/40" />区间套</span>
              </>
            )}
          </div>
        }
      />

      <div className="w-full px-5 py-4 space-y-4">
        {/* 控制栏 */}
        <div className="flex items-center gap-3 flex-wrap">
          <div className="w-72">
            <StockFinancialSearch
              onSelect={(sym, nm) => { setSymbol(sym); setName(nm) }}
              assetTypes="stock,etf,index"
            />
          </div>
          {symbol && (
            <span className="flex items-baseline gap-2">
              <span className="text-sm text-foreground">{name || symbol}</span>
              <span className="text-[10px] font-mono text-muted">{symbol}</span>
            </span>
          )}
          <div className="flex items-center gap-1 ml-auto">
            <span className="text-[10px] text-muted">级别</span>
            {LEVEL_OPTIONS.map(opt => (
              <button
                key={opt.value}
                type="button"
                onClick={() => setLevel(opt.value)}
                className={`px-2 py-1 rounded-btn text-xs transition-colors ${
                  level === opt.value
                    ? 'bg-sky-400/[0.12] text-sky-300 border border-sky-400/30'
                    : 'text-secondary hover:bg-elevated border border-transparent'
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>
          <button
            type="button"
            onClick={() => setNestedOn(v => !v)}
            disabled={!isDaily}
            title={isDaily ? '月线 → 周线 → 日线 逐级套背驰, 叠加在日线图上' : '区间套只在日线级别显示'}
            className={`px-2 py-1 rounded-btn text-xs transition-colors border ${
              showNested
                ? 'bg-amber-400/[0.12] text-amber-300 border-amber-400/30'
                : 'text-secondary hover:bg-elevated border-transparent'
            } ${isDaily ? '' : 'opacity-40 cursor-not-allowed'}`}
          >
            区间套
          </button>
          {showNested && (
            <div className="flex items-center gap-1">
              {([['overlay', '叠加'], ['linked', '联动']] as const).map(([v, label]) => (
                <button
                  key={v}
                  type="button"
                  onClick={() => setNestedView(v)}
                  title={v === 'overlay' ? '周 / 月线笔与区间色带叠加在日线图上' : '周线图与日线图上下排列, 缩放平移按日期同步'}
                  className={`px-2 py-1 rounded-btn text-xs transition-colors border ${
                    nestedView === v
                      ? 'bg-amber-400/[0.12] text-amber-300 border-amber-400/30'
                      : 'text-secondary hover:bg-elevated border-transparent'
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>
          )}
          <div className={`flex items-center gap-1 ${isDaily ? '' : 'opacity-40 pointer-events-none'}`}
               title={isDaily ? undefined : '周线 / 月线取全部历史, 不按日数裁剪'}>
            <span className="text-[10px] text-muted" title={isDaily ? `结构固定按最近 ${ANALYSIS_DAYS} 个交易日计算, 这里只选择显示范围` : undefined}>
              {isDaily ? '显示' : '全部历史'}
            </span>
            {DAY_OPTIONS.map(opt => (
              <button
                key={opt.value}
                type="button"
                onClick={() => setDays(opt.value)}
                className={`px-2 py-1 rounded-btn text-xs transition-colors ${
                  days === opt.value
                    ? 'bg-sky-400/[0.12] text-sky-300 border border-sky-400/30'
                    : 'text-secondary hover:bg-elevated border border-transparent'
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>
          <div className="flex items-center gap-1">
            <span className="text-[10px] text-muted" title="可多选; 只影响图上画哪些结构, 不影响计算">图层</span>
            {LAYER_OPTIONS.map(opt => (
              <button
                key={opt.key}
                type="button"
                aria-pressed={layers[opt.key]}
                onClick={() => toggleLayer(opt.key)}
                className={`px-2 py-1 rounded-btn text-xs transition-colors ${
                  layers[opt.key]
                    ? 'bg-sky-400/[0.12] text-sky-300 border border-sky-400/30'
                    : 'text-secondary hover:bg-elevated border border-transparent'
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>
          <div className="flex items-center gap-1">
            <span className="text-[10px] text-muted">口径</span>
            {PRICE_MODE_OPTIONS.map(opt => (
              <button
                key={opt.value}
                type="button"
                onClick={() => setPriceMode(opt.value)}
                className={`px-2 py-1 rounded-btn text-xs transition-colors ${
                  priceMode === opt.value
                    ? 'bg-sky-400/[0.12] text-sky-300 border border-sky-400/30'
                    : 'text-secondary hover:bg-elevated border border-transparent'
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>
        </div>

        {/* 主体: 左图 + 右摘要 */}
        <div className="grid grid-cols-[1fr_320px] gap-4 items-start">
          <div className="min-w-0 rounded-card border border-border bg-elevated/30 p-3 relative">
            {linked && (
              <LinkedWeeklyChart
                layers={layers}
                symbol={symbol}
                priceMode={priceMode}
                dailyFrom={viewFrom ?? chan.data?.dates?.[0]}
                chains={nested.data?.chains ?? []}
                syncRange={linkRange?.from === 'day' ? linkRange : null}
                onRangeChange={(start, end) => setLinkRange({ start, end, from: 'week' })}
              />
            )}
            {linked && <div className="text-[10px] text-muted px-1 pt-2 pb-1">日线 · 缩放 / 平移与上方周线图按日期同步</div>}
            {/* 图表容器常驻渲染 (铁律 #2): loading/empty 用覆盖层, 不做分支切换 */}
            <EChartsCandlestick
              data={ohlc}
              markers={markers}
              chanOverlay={overlay}
              height={linked ? 400 : 520}
              visibleBars="all"
              showMA={false}
              syncRange={linked && linkRange?.from === 'week' ? linkRange : displayRange}
              onVisibleRangeChange={linked ? (start, end) => setLinkRange({ start, end, from: 'day' }) : undefined}
            />
            {!symbol && (
              <div className="absolute inset-0 grid place-items-center bg-base/70">
                <EmptyState
                  icon={GitBranch}
                  title="选择一只标的开始缠论结构分析"
                  hint="搜索代码或名称, 查看包含处理后的分型、笔、线段、中枢与买卖点。"
                />
              </div>
            )}
            {loading && (
              <div className="absolute inset-0 grid place-items-center bg-base/60">
                <div className="flex items-center gap-2 text-sm text-muted">
                  <Loader2 className="h-4 w-4 animate-spin" />
                  正在计算缠论结构…
                </div>
              </div>
            )}
            {errorText && (
              <div className="absolute inset-0 grid place-items-center bg-base/80 px-6">
                <div className="flex items-start gap-2 text-sm text-[#E8A33D] max-w-md">
                  <AlertTriangle className="h-4 w-4 mt-0.5 shrink-0" />
                  <div>
                    <div className="font-medium">缠论结构接口不可用</div>
                    <div className="mt-1 text-xs text-muted break-words">{errorText}</div>
                    <div className="mt-1 text-xs text-muted">
                      请确认后端已加载 chan.analysis 扩展 (backend/app/custom/chan)。
                    </div>
                  </div>
                </div>
              </div>
            )}
          </div>

          {/* 右栏: 摘要 + 中枢 + 买卖点 */}
          <div className="space-y-3">
            {showNested && (
              <NestedPanel
                loading={nested.isLoading}
                error={nested.error instanceof Error ? nested.error.message : null}
                chains={nested.data?.chains ?? []}
                levels={nested.data?.levels}
              />
            )}
            <div className="rounded-card border border-border bg-elevated/30 p-3 space-y-2">
              <div className="flex items-center gap-2 text-xs text-muted">
                <Target className="h-3.5 w-3.5" />
                结构摘要
              </div>
              {summary ? (
                <>
                  <div className="flex items-center gap-3">
                    <span className={`text-base font-semibold ${TREND_COLOR[summary.trend] ?? 'text-foreground'}`}>
                      {TREND_LABEL[summary.trend] ?? summary.trend}
                    </span>
                    <span className="text-[10px] font-mono text-muted">
                      {summary.status === 'ok' ? '口径正常' : summary.status}
                    </span>
                  </div>
                  <dl className="grid grid-cols-2 gap-x-3 gap-y-1 text-[11px]">
                    <Stat label="K 线" value={`${summary.bar_count} 根`} />
                    <Stat label="分型" value={`${summary.fractal_count} 个`} />
                    <Stat label="笔" value={`${summary.stroke_count} 笔`} />
                    <Stat label="线段" value={`${summary.segment_count} 段`} />
                    <Stat label="中枢" value={`${summary.pivot_count} 个`} />
                    <Stat label="段中枢" value={`${summary.segment_pivot_count ?? 0} 个`} />
                    <Stat label="信号" value={`${summary.signal_count} 个`} />
                    <Stat label="口径" value={summary.price_mode} />
                    <Stat label="锚点" value={summary.adj_anchor_date ?? '—'} />
                  </dl>
                  {(summary.warnings ?? []).length > 0 && (
                    <div className="text-[10px] text-[#E8A33D] leading-relaxed">
                      {summary.warnings.map(w => <div key={w}>· {w}</div>)}
                    </div>
                  )}
                </>
              ) : (
                <div className="text-xs text-muted">—</div>
              )}
            </div>

            <div className="rounded-card border border-border bg-elevated/30 p-3">
              <div className="flex items-center gap-2 text-xs text-muted mb-2">
                <Layers className="h-3.5 w-3.5" />
                中枢 ({pivots.length})
              </div>
              {pivots.length === 0 ? (
                <div className="text-[11px] text-muted">未构成中枢</div>
              ) : (
                <table className="w-full text-[11px]">
                  <thead>
                    <tr className="text-muted">
                      <th className="text-left font-normal pb-1">区间</th>
                      <th className="text-right font-normal pb-1">ZG / ZD</th>
                      <th className="text-right font-normal pb-1">笔数</th>
                    </tr>
                  </thead>
                  <tbody className="font-mono">
                    {pivots.map((p, i) => (
                      <tr key={`${p.start_date}-${i}`} className="border-t border-border/60">
                        <td className="py-1 pr-2 whitespace-nowrap">{p.start_date.slice(5)} ~ {p.end_date.slice(5)}</td>
                        <td className="py-1 pl-2 text-right whitespace-nowrap">{fmtNum(p.zg)} / {fmtNum(p.zd)}</td>
                        <td className="py-1 pl-2 text-right">{p.stroke_count}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>

            <div className="rounded-card border border-border bg-elevated/30 p-3">
              <div className="flex items-center gap-2 text-xs text-muted mb-2">
                <Layers className="h-3.5 w-3.5" />
                段中枢 ({segmentPivots.length})
              </div>
              {segmentPivots.length === 0 ? (
                <div className="text-[11px] text-muted">未构成段中枢</div>
              ) : (
                <table className="w-full text-[11px]">
                  <thead>
                    <tr className="text-muted">
                      <th className="text-left font-normal pb-1">区间</th>
                      <th className="text-right font-normal pb-1">ZG / ZD</th>
                      <th className="text-right font-normal pb-1">段数</th>
                    </tr>
                  </thead>
                  <tbody className="font-mono">
                    {segmentPivots.map((p, i) => (
                      <tr key={`${p.start_date}-${i}`} className="border-t border-border/60">
                        <td className="py-1 pr-2 whitespace-nowrap">{p.start_date.slice(5)} ~ {p.end_date.slice(5)}</td>
                        <td className="py-1 pl-2 text-right whitespace-nowrap">{fmtNum(p.zg)} / {fmtNum(p.zd)}</td>
                        <td className="py-1 pl-2 text-right">{p.stroke_count}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>

            <div className="rounded-card border border-border bg-elevated/30 p-3">
              <div className="flex items-center gap-2 text-xs text-muted mb-2">
                <GitBranch className="h-3.5 w-3.5" />
                买卖点 ({signals.length})
              </div>
              {signals.length === 0 ? (
                <div className="text-[11px] text-muted">当前样本无买卖点</div>
              ) : (
                <ul className="space-y-1">
                  {signals.map((sig, i) => (
                    <li key={`${sig.kind}-${sig.date}-${i}`} className="text-[11px] flex items-baseline gap-2">
                      <span className={sig.kind.startsWith('b') ? 'text-[#C74040]' : 'text-[#2D9B65]'}>
                        {sig.label}
                      </span>
                      <span className="font-mono text-muted">{sig.date}</span>
                      <span className="font-mono text-muted">@{fmtNum(sig.price)}</span>
                    </li>
                  ))}
                </ul>
              )}
            </div>

            <div className="rounded-card border border-border bg-elevated/30 p-3">
              <div className="flex items-center gap-2 text-xs text-muted mb-2">
                <TriangleAlert className="h-3.5 w-3.5" />
                背驰 ({divergences.length})
              </div>
              {divergences.length === 0 ? (
                <div className="text-[11px] text-muted">当前样本无背驰</div>
              ) : (
                <ul className="space-y-1">
                  {divergences.map((d, i) => (
                    <li key={`${d.date}-${i}`} className="text-[11px] flex items-baseline gap-2">
                      <span className={d.scope === 'trend' ? 'text-[#FACC15]' : 'text-muted'}>
                        {d.scope === 'trend' ? '趋势背驰' : '盘整背驰'}
                      </span>
                      <span className="font-mono text-muted">{d.date}</span>
                      <span className="font-mono text-muted">@{fmtNum(d.price)}</span>
                      <span className="font-mono text-muted text-[10px]">
                        {d.direction === 'down' ? '底' : '顶'}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
              <div className="mt-2 text-[10px] text-muted leading-relaxed">
                盘整背驰只作结构标记, 不产生买卖点。
              </div>
            </div>

            <div className="rounded-card border border-border bg-elevated/30 p-3">
              <div className="flex items-center gap-2 text-xs text-muted mb-2">
                <TriangleAlert className="h-3.5 w-3.5" />
                段背驰 ({segmentDivergences.length})
              </div>
              {segmentDivergences.length === 0 ? (
                <div className="text-[11px] text-muted">当前样本无段背驰</div>
              ) : (
                <ul className="space-y-1">
                  {segmentDivergences.map((d, i) => (
                    <li key={`${d.date}-${i}`} className="text-[11px] flex items-baseline gap-2">
                      <span className={d.scope === 'trend' ? 'text-[#FB923C]' : 'text-muted'}>
                        {d.scope === 'trend' ? '段趋势背驰' : '段盘整背驰'}
                      </span>
                      <span className="font-mono text-muted">{d.date}</span>
                      <span className="font-mono text-muted">@{fmtNum(d.price)}</span>
                      <span className="font-mono text-muted text-[10px]">
                        {d.direction === 'down' ? '底' : '顶'}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
              <div className="mt-2 text-[10px] text-muted leading-relaxed">
                段背驰与笔背驰同构, 比较单元是线段。
              </div>
            </div>

            <div className="rounded-card border border-border bg-elevated/30 p-3">
              <div className="text-xs text-muted mb-2">最近 5 笔</div>
              {strokes.length === 0 ? (
                <div className="text-[11px] text-muted">未构成笔</div>
              ) : (
                <table className="w-full text-[11px]">
                  <tbody className="font-mono">
                    {strokes.slice(-5).map((s, i) => (
                      <tr key={`${s.start_date}-${i}`} className="border-t border-border/60">
                        <td className="py-1 pr-2 whitespace-nowrap">{s.start_date.slice(5)} ~ {s.end_date.slice(5)}</td>
                        <td className={`py-1 pl-2 text-right ${s.direction === 'up' ? 'text-[#C74040]' : 'text-[#2D9B65]'}`}>
                          {s.direction === 'up' ? '涨' : '跌'}
                        </td>
                        <td className="py-1 pl-2 text-right text-muted">{s.k_count}K</td>
                        <td className="py-1 pl-2 text-right text-muted">力度 {fmtNum(s.strength, 1)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
          </div>
        </div>
      </div>
    </>
  )
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex items-baseline justify-between gap-2">
      <dt className="text-muted">{label}</dt>
      <dd className="font-mono">{value}</dd>
    </div>
  )
}


/** 区间套链条列表: 只列套到次级别的链 (深度 ≥ 2), 最近的在前; 节点注明趋势 / 盘整 */
function NestedPanel({
  loading,
  error,
  chains,
  levels,
}: {
  loading: boolean
  error: string | null
  chains: ChanNestedNode[]
  levels?: Partial<Record<ChanLevel, { status: string; bar_count?: number; first_date?: string | null }>>
}) {
  const nestedChains = chains.filter(c => c.depth >= 2).slice().reverse()
  const single = chains.length - nestedChains.length
  const renderNode = (n: ChanNestedNode, indent: number): ReactNode => (
    <div key={`${n.level}-${n.stroke_index}-${indent}`}>
      <div className="text-[11px] flex items-baseline gap-2" style={{ paddingLeft: indent * 12 }}>
        <span className={n.scope === 'trend' ? 'text-[#FACC15]' : 'text-muted'}>{nestedLabel(n)}</span>
        <span className="font-mono text-muted">{n.start_date.slice(2)} ~ {n.end_date.slice(2)}</span>
        {!n.next_level_covered && n.children.length === 0 && n.level !== '1d' && (
          <span className="text-[10px] text-muted">次级别无样本</span>
        )}
      </div>
      {n.children.map(c => renderNode(c, indent + 1))}
    </div>
  )
  return (
    <div className="rounded-card border border-amber-400/30 bg-elevated/30 p-3">
      <div className="flex items-center gap-2 text-xs text-amber-300 mb-2">
        <Layers className="h-3.5 w-3.5" />
        区间套 ({nestedChains.length})
      </div>
      {loading ? (
        <div className="flex items-center gap-2 text-[11px] text-muted">
          <Loader2 className="h-3 w-3 animate-spin" />计算月线 / 周线 / 日线…
        </div>
      ) : error ? (
        <div className="text-[11px] text-[#E8A33D] break-words">{error}</div>
      ) : nestedChains.length === 0 ? (
        <div className="text-[11px] text-muted">没有套到次级别的背驰链</div>
      ) : (
        <div className="space-y-2 max-h-72 overflow-y-auto">
          {nestedChains.map(c => (
            <div key={`${c.level}-${c.stroke_index}`} className="border-t border-border/60 pt-1 first:border-t-0 first:pt-0">
              {renderNode(c, 0)}
            </div>
          ))}
        </div>
      )}
      <div className="mt-2 text-[10px] text-muted leading-relaxed">
        区间 = 高级别背驰笔的起点 ~ 终点; 次级别同方向背驰笔的终点落在区间内即套上。
        另有 {single} 个未套到次级别的周 / 月线背驰。
        {levels?.['1d']?.first_date && <> 日线样本自 {levels['1d'].first_date} 起。</>}
        只作展示, 不进选股与信号。
      </div>
    </div>
  )
}


/**
 * 联动视图上方的周线图: 只显示与日线样本同一时间段的周 K (更早的周线笔对日线无意义),
 * 叠加周线笔、线段与区间色带 (月线色带 + 周线色带)。
 * 周 K 的蜡烛与结构都复用周线级别的查询缓存 (切到周线级别时已取过就不重复请求)。
 */
function LinkedWeeklyChart({
  layers,
  symbol,
  priceMode,
  dailyFrom,
  chains,
  syncRange,
  onRangeChange,
}: {
  layers: Layers
  symbol: string
  priceMode: PriceMode
  dailyFrom: string | undefined
  chains: ChanNestedNode[]
  syncRange: { start: string; end: string } | null
  onRangeChange: (start: string, end: string) => void
}) {
  const kline = useQuery({
    queryKey: QK.chanKlineFull(symbol),
    queryFn: () =>
      api.klineDaily(symbol, 120, { start: FULL_HISTORY_START, end: new Date().toISOString().slice(0, 10) }),
    enabled: !!symbol,
    staleTime: 60_000,
  })
  const week = useQuery({
    queryKey: QK.chanStructure(symbol, 250, priceMode, undefined, '1w'),
    queryFn: () => api.chanStructure(symbol, 250, priceMode, undefined, 'structure,signals,divergences', '1w'),
    enabled: !!symbol,
    staleTime: 60_000,
    retry: false,
  })

  // 周 K 左沿: 日线样本起点所在那一周的周末日 (周 K 日期 = 周期最后一个交易日)
  const ohlc: OHLC[] = useMemo(() => {
    const rows = resampleOhlc(
      (kline.data?.rows ?? []).map(r => ({
        date: r.date, open: r.open, high: r.high, low: r.low, close: r.close, volume: r.volume,
      })),
      '1w',
    )
    const firstKey = dailyFrom ? isoWeekKey(dailyFrom) : null
    const picked = firstKey == null ? rows : rows.filter(r => isoWeekKey(r.date) >= firstKey)
    // 非前复权: 与主图同口径, 按同日「结构收盘 / 前复权收盘」比例换算
    const modeClose = new Map<string, number>()
    if (priceMode !== 'qfq' && week.data?.price_mode === priceMode) {
      week.data.dates.forEach((d, i) => modeClose.set(d, week.data!.closes[i]))
    }
    return picked.flatMap(row => {
      let k = 1
      if (priceMode !== 'qfq') {
        const target = modeClose.get(row.date)
        if (target == null || !row.close) return []
        k = target / row.close
      }
      return [{ ...row, open: row.open * k, high: row.high * k, low: row.low * k, close: row.close * k }]
    })
  }, [kline.data, week.data, dailyFrom, priceMode])

  const overlay: ChanChartOverlay | undefined = useMemo(() => {
    const data = week.data
    const from = ohlc[0]?.date
    if (!data || !from) return undefined

    // 只取月线 / 周线色带 (日线色带画在下方日线图)
    const bands = flattenBands(chains, from).filter(b => b.tier <= 1)
    return {
      strokes: (layers.strokes ? data.strokes ?? [] : []).flatMap(x => clipStroke(x, from) ?? []),
      segments: (layers.segments ? data.segments ?? [] : []).flatMap(x => clipStroke(x, from) ?? []),
      divergences: (data.divergences ?? [])
        .filter(d => d.diverged && d.date >= from)
        .map(d => ({ date: d.date, price: d.price, direction: d.direction, scope: d.scope, diverged: d.diverged })),
      nestedBands: bands,
    }
  }, [week.data, ohlc, chains, layers])

  const loading = kline.isLoading || week.isLoading
  return (
    <div className="relative">
      <div className="text-[10px] text-muted px-1 pb-1">周线 · 与日线样本同一时间段</div>
      <EChartsCandlestick
        data={ohlc}
        chanOverlay={overlay}
        height={260}
        visibleBars="all"
        showMA={false}
        showInfoBar={false}
        syncRange={syncRange}
        onVisibleRangeChange={onRangeChange}
      />
      {loading && (
        <div className="absolute inset-0 grid place-items-center bg-base/60">
          <Loader2 className="h-4 w-4 animate-spin text-muted" />
        </div>
      )}
    </div>
  )
}
