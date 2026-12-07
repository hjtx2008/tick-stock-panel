import { useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { AlertTriangle, BellRing, GitBranch, Loader2, Play, Save, Search, Send, Trash2, Upload } from 'lucide-react'
import { PageHeader } from '@/components/PageHeader'
import { EmptyState } from '@/components/EmptyState'
import { api, type ChanScreenMatch, type ChanScreenPlan, type ChanScreenPlanIn } from '@/lib/api'
import { QK } from '@/lib/queryKeys'

const DAY_OPTIONS = [
  { value: 120, label: '120 日' },
  { value: 250, label: '250 日' },
  { value: 500, label: '500 日' },
]

const SIGNAL_KINDS = [
  { value: 'b1', label: '一买' },
  { value: 'b2', label: '二买' },
  { value: 'b3', label: '三买' },
  { value: 's1', label: '一卖' },
  { value: 's2', label: '二卖' },
  { value: 's3', label: '三卖' },
  { value: 'b1s', label: '结构一买' },
  { value: 's1s', label: '结构一卖' },
]

const TREND_OPTIONS = [
  { value: 'up', label: '上涨' },
  { value: 'down', label: '下跌' },
  { value: 'oscillation', label: '盘整' },
]

const SCOPE_OPTIONS = [
  { value: 'trend', label: '趋势背驰' },
  { value: 'consolidation', label: '盘整背驰' },
]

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

const SIGNAL_LABEL: Record<string, string> = {
  b1: '一买',
  b2: '二买',
  b3: '三买',
  s1: '一卖',
  s2: '二卖',
  s3: '三卖',
  b1s: '结构一买',
  s1s: '结构一卖',
}

function fmtNum(value: number | undefined | null, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return '—'
  return value.toFixed(digits)
}

function toggle<T>(list: T[], value: T): T[] {
  return list.includes(value) ? list.filter(v => v !== value) : [...list, value]
}

function Chip({
  active,
  onClick,
  children,
}: {
  active: boolean
  onClick: () => void
  children: React.ReactNode
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={`px-2 py-1 rounded-btn text-xs transition-colors ${
        active
          ? 'bg-sky-400/[0.12] text-sky-300 border border-sky-400/30'
          : 'text-secondary hover:bg-elevated border border-transparent'
      }`}
    >
      {children}
    </button>
  )
}

/**
 * 缠论选股器 (后端扩展 chan.analysis)。
 *
 * 结构口径与「缠论结构」页完全一致 (默认前复权, 锚点=样本末日) ——
 * 选出来的票点进详情页看到的结构与这里判定的完全一致。
 */
export function ChanScreenPage() {
  const [days, setDays] = useState(250)
  const [signalKinds, setSignalKinds] = useState<string[]>([])
  const [trend, setTrend] = useState<string[]>([])
  const [scope, setScope] = useState<string[]>([])
  const [requireDivergence, setRequireDivergence] = useState(false)
  const [requireSegmentDivergence, setRequireSegmentDivergence] = useState(false)
  const [requireSegmentPivot, setRequireSegmentPivot] = useState(false)
  const [maxSignalAge, setMaxSignalAge] = useState(0)
  const [symbolText, setSymbolText] = useState('')

  const payload = useMemo(
    () => ({
      days,
      limit: 200,
      signal_kinds: signalKinds,
      trend,
      divergence_scope: scope,
      require_divergence: requireDivergence,
      require_segment_divergence: requireSegmentDivergence,
      require_segment_pivot: requireSegmentPivot,
      max_signal_age: maxSignalAge,
      symbols: symbolText
        .split(/[\s,;]+/)
        .map(s => s.trim().toUpperCase())
        .filter(Boolean),
    }),
    [
      days,
      signalKinds,
      trend,
      scope,
      requireDivergence,
      requireSegmentDivergence,
      requireSegmentPivot,
      maxSignalAge,
      symbolText,
    ],
  )

  const scan = useMutation({
    mutationFn: () => api.chanScreen(payload),
  })

  /** 把一套方案的条件填回上方表单 (之后可修改并「更新」或另存) */
  const loadPlan = (p: ChanScreenPlan) => {
    setDays(p.days)
    setSignalKinds(p.signal_kinds)
    setTrend(p.trend)
    setScope(p.divergence_scope)
    setRequireDivergence(p.require_divergence)
    setRequireSegmentDivergence(p.require_segment_divergence)
    setRequireSegmentPivot(p.require_segment_pivot)
    setMaxSignalAge(p.max_signal_age)
    setSymbolText(p.symbols.join(' '))
  }

  const matches: ChanScreenMatch[] = scan.data?.matches ?? []
  const errorText = scan.error instanceof Error ? scan.error.message : null

  return (
    <>
      <PageHeader
        title="缠论选股"
        subtitle="按缠论结构筛选标的 · 前复权口径 · 与结构页结论一致"
        right={
          <div className="flex items-center gap-2 text-[10px] text-muted">
            <span>全市场扫描约 8 秒</span>
          </div>
        }
      />

      <div className="w-full px-5 py-4 space-y-4">
        {/* 条件栏 */}
        <div className="rounded-card border border-border bg-elevated/30 p-3 space-y-2">
          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-[10px] text-muted w-16">样本</span>
            {DAY_OPTIONS.map(opt => (
              <Chip key={opt.value} active={days === opt.value} onClick={() => setDays(opt.value)}>
                {opt.label}
              </Chip>
            ))}
            <span className="text-[10px] text-muted w-16 ml-2">买卖点</span>
            {SIGNAL_KINDS.map(opt => (
              <Chip
                key={opt.value}
                active={signalKinds.includes(opt.value)}
                onClick={() => setSignalKinds(v => toggle(v, opt.value))}
              >
                {opt.label}
              </Chip>
            ))}
          </div>

          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-[10px] text-muted w-16">走势</span>
            {TREND_OPTIONS.map(opt => (
              <Chip
                key={opt.value}
                active={trend.includes(opt.value)}
                onClick={() => setTrend(v => toggle(v, opt.value))}
              >
                {opt.label}
              </Chip>
            ))}
            <span className="text-[10px] text-muted w-16 ml-2">背驰形态</span>
            {SCOPE_OPTIONS.map(opt => (
              <Chip
                key={opt.value}
                active={scope.includes(opt.value)}
                onClick={() => setScope(v => toggle(v, opt.value))}
              >
                {opt.label}
              </Chip>
            ))}
          </div>

          <div className="flex items-center gap-3 flex-wrap">
            <span className="text-[10px] text-muted w-16">其它条件</span>
            <label className="flex items-center gap-1 text-xs text-secondary cursor-pointer">
              <input
                type="checkbox"
                checked={requireDivergence}
                onChange={e => setRequireDivergence(e.target.checked)}
              />
              必须有笔背驰
            </label>
            <label className="flex items-center gap-1 text-xs text-secondary cursor-pointer">
              <input
                type="checkbox"
                checked={requireSegmentDivergence}
                onChange={e => setRequireSegmentDivergence(e.target.checked)}
              />
              必须有段背驰
            </label>
            <label className="flex items-center gap-1 text-xs text-secondary cursor-pointer">
              <input
                type="checkbox"
                checked={requireSegmentPivot}
                onChange={e => setRequireSegmentPivot(e.target.checked)}
              />
              必须有段中枢
            </label>
            <label className="flex items-center gap-1 text-xs text-secondary">
              信号新鲜度
              <input
                type="number"
                min={0}
                max={500}
                value={maxSignalAge}
                onChange={e => setMaxSignalAge(Math.max(0, Number(e.target.value) || 0))}
                className="w-16 bg-base border border-border rounded-btn px-1 py-0.5 text-xs font-mono"
              />
              根内 (0 = 不限)
            </label>
          </div>

          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-[10px] text-muted w-16">股票池</span>
            <input
              type="text"
              value={symbolText}
              onChange={e => setSymbolText(e.target.value)}
              placeholder="留空 = 全市场; 或输入代码, 逗号/空格分隔"
              className="flex-1 min-w-[240px] bg-base border border-border rounded-btn px-2 py-1 text-xs font-mono"
            />
            <button
              type="button"
              onClick={() => scan.mutate()}
              disabled={scan.isPending}
              className="flex items-center gap-1 px-3 py-1 rounded-btn text-xs bg-sky-400/[0.12] text-sky-300 border border-sky-400/30 disabled:opacity-50"
            >
              {scan.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Search className="h-3.5 w-3.5" />}
              {scan.isPending ? '扫描中…' : '开始扫描'}
            </button>
          </div>
        </div>

        <PlansPanel current={payload} onLoad={loadPlan} />

        {/* 结果 */}
        <div className="rounded-card border border-border bg-elevated/30 p-3">
          <div className="flex items-center gap-2 text-xs text-muted mb-2">
            <GitBranch className="h-3.5 w-3.5" />
            命中 ({matches.length})
            {scan.data && (
              <span className="text-[10px] font-mono">
                扫描 {scan.data.scanned} 只 · 命中 {scan.data.total_matched} 只 · {scan.data.elapsed_ms} ms
                {scan.data.as_of ? ` · 数据截至 ${scan.data.as_of}` : ''}
              </span>
            )}
          </div>

          {errorText ? (
            <div className="flex items-start gap-2 text-sm text-[#E8A33D]">
              <AlertTriangle className="h-4 w-4 mt-0.5 shrink-0" />
              <div className="text-xs break-words">{errorText}</div>
            </div>
          ) : scan.isPending ? (
            <div className="flex items-center gap-2 text-sm text-muted py-6">
              <Loader2 className="h-4 w-4 animate-spin" />
              正在扫描全市场缠论结构…
            </div>
          ) : !scan.data ? (
            <EmptyState
              icon={Search}
              title="设定条件后点击「开始扫描」"
              hint="全市场扫描约 8 秒; 也可以填入代码缩小股票池。"
            />
          ) : matches.length === 0 ? (
            <div className="text-[11px] text-muted py-4">没有符合条件的标的</div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-[11px]">
                <thead>
                  <tr className="text-muted">
                    <th className="text-left font-normal pb-1">标的</th>
                    <th className="text-right font-normal pb-1">现价</th>
                    <th className="text-left font-normal pb-1">走势</th>
                    <th className="text-left font-normal pb-1">买卖点</th>
                    <th className="text-right font-normal pb-1">笔/段</th>
                    <th className="text-right font-normal pb-1">中枢/段中枢</th>
                    <th className="text-left font-normal pb-1">背驰</th>
                  </tr>
                </thead>
                <tbody className="font-mono">
                  {matches.map(m => (
                    <tr key={m.symbol} className="border-t border-border/60 hover:bg-elevated/50">
                      <td className="py-1 pr-2 whitespace-nowrap">
                        <Link
                          to={`/chan?symbol=${encodeURIComponent(m.symbol)}`}
                          className="text-sky-300 hover:underline"
                        >
                          {m.name || m.symbol}
                        </Link>
                        <span className="ml-2 text-muted">{m.symbol}</span>
                      </td>
                      <td className="py-1 pr-2 text-right">{fmtNum(m.last_close)}</td>
                      <td className={`py-1 pr-2 ${TREND_COLOR[m.trend] ?? ''}`}>
                        {TREND_LABEL[m.trend] ?? m.trend}
                      </td>
                      <td className="py-1 pr-2 whitespace-nowrap">
                        {m.signals.length === 0 ? (
                          <span className="text-muted">—</span>
                        ) : (
                          m.signals.slice(-6).map(s => (
                            <span
                              key={`${s.kind}-${s.date}`}
                              className={`mr-1 ${s.kind.startsWith('b') ? 'text-[#C74040]' : 'text-[#2D9B65]'}`}
                              title={`${s.date} @${fmtNum(s.price)}`}
                            >
                              {SIGNAL_LABEL[s.kind] ?? s.kind}
                            </span>
                          ))
                        )}
                      </td>
                      <td className="py-1 pr-2 text-right text-muted">
                        {m.stroke_count}/{m.segment_count}
                      </td>
                      <td className="py-1 pr-2 text-right text-muted">
                        {m.pivot_count}/{m.segment_pivot_count}
                      </td>
                      <td className="py-1 whitespace-nowrap">
                        {m.divergences.filter(d => d.diverged).length > 0 && (
                          <span className="text-[#FACC15] mr-1">笔背</span>
                        )}
                        {m.segment_divergences.filter(d => d.diverged).length > 0 && (
                          <span className="text-[#FB923C]">段背</span>
                        )}
                        {m.divergences.filter(d => d.diverged).length === 0 &&
                          m.segment_divergences.filter(d => d.diverged).length === 0 && (
                            <span className="text-muted">—</span>
                          )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </div>
    </>
  )
}


const STATUS_TEXT: Record<string, { label: string; cls: string }> = {
  pushed: { label: '已推送', cls: 'text-[#2D9B65]' },
  notified: { label: '无命中 · 已提示', cls: 'text-[#2D9B65]' },
  no_match: { label: '无命中', cls: 'text-muted' },
  skipped: { label: '未推送', cls: 'text-[#E8A33D]' },
  failed: { label: '失败', cls: 'text-[#C74040]' },
}

/**
 * 定时选股方案: 每天到点 (默认 18:00, 含周末节假日) 依次执行所有启用方案,
 * 命中 > 0 时推送一张飞书卡片 (前 N 只); 命中 0 只默认不推送,
 * 方案开启「无命中也提示」后推送一条「今日无命中」。
 * 飞书 Webhook 复用「设置 → 实时监控」里的全局配置。
 */
function PlansPanel({
  current,
  onLoad,
}: {
  current: Omit<ChanScreenPlanIn, 'name' | 'enabled' | 'notify_empty'> & { limit?: number }
  onLoad: (p: ChanScreenPlan) => void
}) {
  const qc = useQueryClient()
  const plans = useQuery({ queryKey: QK.chanScreenPlans, queryFn: api.chanScreenPlans, staleTime: 30_000 })
  const [name, setName] = useState('')
  const [editingId, setEditingId] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [timeDraft, setTimeDraft] = useState<string | null>(null)

  const done = (data: unknown, msg?: string) => {
    qc.setQueryData(QK.chanScreenPlans, data)
    if (msg) setNotice(msg)
  }
  const fail = (e: unknown) => setNotice(e instanceof Error ? e.message : String(e))

  // 表单只管条件; 启用开关、无命中提示这类方案自身设置在更新时沿用原值
  const body = (existing?: ChanScreenPlan): ChanScreenPlanIn => {
    const { limit: _limit, ...cond } = current
    void _limit
    return {
      ...cond,
      name: name.trim(),
      enabled: existing?.enabled ?? true,
      notify_empty: existing?.notify_empty ?? false,
    }
  }
  const save = useMutation({
    mutationFn: () => {
      const existing = plans.data?.plans.find(p => p.id === editingId)
      return editingId
        ? api.chanScreenPlanUpdate(editingId, body(existing))
        : api.chanScreenPlanCreate(body())
    },
    onSuccess: d => { done(d, editingId ? `已更新方案「${name.trim()}」` : `已保存方案「${name.trim()}」`); setEditingId(null); setName('') },
    onError: fail,
  })
  // 改方案的单个开关 (启用 / 无命中提示), 其余字段原样回写
  const patch = useMutation({
    mutationFn: ({ p, change }: { p: ChanScreenPlan; change: Partial<ChanScreenPlanIn> }) => {
      const { id, summary, last_run_at, last_status, last_matched, last_message, ...rest } = p
      void id; void summary; void last_run_at; void last_status; void last_matched; void last_message
      return api.chanScreenPlanUpdate(p.id, { ...rest, ...change })
    },
    onSuccess: d => done(d),
    onError: fail,
  })
  const remove = useMutation({
    mutationFn: (p: ChanScreenPlan) => api.chanScreenPlanDelete(p.id),
    onSuccess: d => done(d, '已删除'),
    onError: fail,
  })
  const run = useMutation({
    mutationFn: ({ p, push }: { p: ChanScreenPlan; push: boolean }) => api.chanScreenPlanRun(p.id, push),
    onSuccess: d => done(d, d.message),
    onError: fail,
  })
  const setTime = useMutation({
    mutationFn: (hm: string) => {
      const [h, m] = hm.split(':').map(Number)
      return api.chanScreenSchedule(h, m)
    },
    onSuccess: d => { done(d, '运行时间已更新'); setTimeDraft(null) },
    onError: fail,
  })

  const data = plans.data
  const hm = data ? `${String(data.schedule.hour).padStart(2, '0')}:${String(data.schedule.minute).padStart(2, '0')}` : '18:00'
  const busy = run.isPending ? run.variables?.p.id : null

  return (
    <div className="rounded-card border border-border bg-elevated/30 p-3 space-y-2">
      <div className="flex items-center gap-2 flex-wrap text-xs">
        <BellRing className="h-3.5 w-3.5 text-muted" />
        <span className="text-muted">定时选股 · 飞书推送</span>
        <span className="text-[10px] text-muted">
          每天
          <input
            type="time"
            value={timeDraft ?? hm}
            onChange={e => setTimeDraft(e.target.value)}
            className="mx-1 bg-base border border-border rounded-btn px-1 py-0.5 text-xs font-mono"
          />
          执行所有启用方案 (含周末节假日) · 命中 0 只默认不推送 · 卡片列前 {data?.push_top_n ?? 10} 只
        </span>
        {timeDraft && timeDraft !== hm && (
          <button type="button" onClick={() => setTime.mutate(timeDraft)}
                  className="px-2 py-0.5 rounded-btn text-xs bg-sky-400/[0.12] text-sky-300 border border-sky-400/30">
            保存时间
          </button>
        )}
        {data?.next_run_at && (
          <span className="text-[10px] font-mono text-muted">下次 {data.next_run_at.replace('T', ' ').slice(5, 16)}</span>
        )}
        <Link to="/settings?tab=monitoring" className="ml-auto text-[10px] text-sky-300 hover:underline">
          飞书 Webhook 设置
        </Link>
      </div>

      <div className="flex items-center gap-2 flex-wrap">
        <input
          type="text"
          value={name}
          onChange={e => setName(e.target.value)}
          maxLength={40}
          placeholder={editingId ? '方案名称' : '把上方当前条件保存为定时方案, 输入名称'}
          className="w-64 bg-base border border-border rounded-btn px-2 py-1 text-xs"
        />
        <button
          type="button"
          disabled={!name.trim() || save.isPending}
          onClick={() => save.mutate()}
          className="flex items-center gap-1 px-3 py-1 rounded-btn text-xs bg-sky-400/[0.12] text-sky-300 border border-sky-400/30 disabled:opacity-40"
        >
          <Save className="h-3.5 w-3.5" />
          {editingId ? '用当前条件更新方案' : '保存为定时方案'}
        </button>
        {editingId && (
          <button type="button" onClick={() => { setEditingId(null); setName('') }}
                  className="px-2 py-1 rounded-btn text-xs text-secondary hover:bg-elevated">
            取消编辑
          </button>
        )}
        {notice && <span className="text-[11px] text-secondary">{notice}</span>}
      </div>

      {plans.isLoading ? (
        <div className="text-[11px] text-muted">加载方案…</div>
      ) : plans.error ? (
        <div className="text-[11px] text-[#E8A33D]">{plans.error instanceof Error ? plans.error.message : '方案加载失败'}</div>
      ) : !data || data.plans.length === 0 ? (
        <div className="text-[11px] text-muted">还没有定时方案。设好上方条件后, 输入名称保存即可。</div>
      ) : (
        <table className="w-full text-[11px]">
          <thead>
            <tr className="text-muted">
              <th className="text-left font-normal pb-1 w-12">启用</th>
              <th className="text-left font-normal pb-1 w-20" title="命中 0 只时也推送一条「今日无命中」提示">无命中提示</th>
              <th className="text-left font-normal pb-1">方案</th>
              <th className="text-left font-normal pb-1">条件</th>
              <th className="text-left font-normal pb-1">上次运行</th>
              <th className="text-right font-normal pb-1">操作</th>
            </tr>
          </thead>
          <tbody>
            {data.plans.map(p => {
              const st = p.last_status ? STATUS_TEXT[p.last_status] : null
              return (
                <tr key={p.id} className={`border-t border-border/60 ${p.enabled ? '' : 'opacity-50'}`}>
                  <td className="py-1">
                    <input type="checkbox" checked={p.enabled} onChange={() => patch.mutate({ p, change: { enabled: !p.enabled } })} />
                  </td>
                  <td className="py-1">
                    <input
                      type="checkbox"
                      checked={p.notify_empty}
                      title="命中 0 只时也推送一条「今日无命中」提示"
                      onChange={() => patch.mutate({ p, change: { notify_empty: !p.notify_empty } })}
                    />
                  </td>
                  <td className="py-1 pr-2 whitespace-nowrap text-foreground">{p.name}</td>
                  <td className="py-1 pr-2 text-muted">{p.summary}</td>
                  <td className="py-1 pr-2 whitespace-nowrap" title={p.last_message ?? ''}>
                    {p.last_run_at ? (
                      <>
                        <span className="font-mono text-muted">{p.last_run_at.replace('T', ' ').slice(5, 16)}</span>{' '}
                        <span className={st?.cls}>{st?.label ?? p.last_status}</span>
                        {p.last_matched != null && <span className="text-muted"> · {p.last_matched} 只</span>}
                      </>
                    ) : (
                      <span className="text-muted">—</span>
                    )}
                  </td>
                  <td className="py-1 text-right whitespace-nowrap">
                    <IconBtn title="把条件填回上方表单, 修改后可更新" onClick={() => { onLoad(p); setEditingId(p.id); setName(p.name); setNotice(null) }}>
                      <Upload className="h-3.5 w-3.5" />
                    </IconBtn>
                    <IconBtn title="试运行: 只扫描, 不推送, 不写运行记录" disabled={!!busy} onClick={() => run.mutate({ p, push: false })}>
                      {busy === p.id && run.variables?.push === false ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
                    </IconBtn>
                    <IconBtn title="立即执行并推送飞书 (与定时任务相同)" disabled={!!busy} onClick={() => run.mutate({ p, push: true })}>
                      {busy === p.id && run.variables?.push ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Send className="h-3.5 w-3.5" />}
                    </IconBtn>
                    <IconBtn title="删除方案" onClick={() => { if (window.confirm(`删除方案「${p.name}」?`)) remove.mutate(p) }}>
                      <Trash2 className="h-3.5 w-3.5" />
                    </IconBtn>
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      )}
    </div>
  )
}

function IconBtn({
  title,
  onClick,
  disabled,
  children,
}: {
  title: string
  onClick: () => void
  disabled?: boolean
  children: React.ReactNode
}) {
  return (
    <button
      type="button"
      title={title}
      onClick={onClick}
      disabled={disabled}
      className="ml-1 p-1 rounded-btn text-secondary hover:bg-elevated hover:text-foreground disabled:opacity-40"
    >
      {children}
    </button>
  )
}
