// 对话与多 Agent 编排（从原 Chat.vue 的 setup 中抽离）
// 职责：连接检测 / 发消息 / 编排 SSE 事件渲染 / 截图导入 / 暂存确认 / 用户画像
import { ref, type Ref } from 'vue'
import type { Msg, ThinkingStep } from '../types'
import {
  sendChat,
  chatStream,
  checkHealth,
  importImage,
  orchestrate,
  commitRecords,
  getMemory,
  type MemoryEntry,
  type OrchestrateEvent,
} from '../api/client'
import { agentMeta } from '../constants/agents'

export interface PendingCommit {
  count: number
  records?: any[]
}

export function useAgentChat(opts: {
  messages: Ref<Msg[]>
  /** 首条消息发出时回调：用于把「新会话」重命名为问题标题 */
  onFirstMessage?: (text: string) => void
}) {
  const { messages } = opts

  const busy = ref(false)
  const uploading = ref(false)
  const orchestrating = ref(false)
  const conn = ref<'checking' | 'ok' | 'err'>('checking')
  const connText = ref('连接检测中')
  const pendingCommit = ref<PendingCommit | null>(null)
  const profile = ref<MemoryEntry[]>([])

  // ---------- 连接状态 ----------
  async function refreshConn() {
    try {
      await checkHealth()
      conn.value = 'ok'
      connText.value = '已连接'
    } catch {
      conn.value = 'err'
      connText.value = '无法连接后端'
    }
  }

  // ---------- 用户画像（USER 长期记忆） ----------
  async function loadProfile() {
    try {
      const d = await getMemory()
      profile.value = d.user || []
    } catch {
      profile.value = []
    }
  }

  // ---------- 编排事件 → 内联时间轴 ----------
  function pushThinking(): Msg {
    const t: Msg = { role: 'thinking', thinking: { steps: [], status: 'running' } }
    messages.value.push(t)
    return t
  }

  /**
   * 取/建一个步骤节点：**优先按稳定 id 匹配**，没有 id 才回退按 agent 名。
   * 为什么必须按 id：评审后触发的「planner 重写」agent 名还是 planner，
   * 按名字去重会把重写结果覆盖到原来那条上——用户看不到「重写」这一步，
   * 而它恰恰是本项目最值得讲的一段（Generator-Critic 闭环）。
   */
  function stepOf(
    steps: ThinkingStep[],
    name: string,
    key?: string,
    rewrite?: boolean,
  ): ThinkingStep {
    const hit = key ? steps.find((x) => x.key === key) : steps.find((x) => x.name === name)
    if (hit) return hit
    const s: ThinkingStep = {
      name,
      key,
      label: agentMeta(name).label + (rewrite ? ' · 重写' : ''),
      status: 'idle',
    }
    steps.push(s)
    return s
  }

  // Supervisor 派发哪个子 Agent 就显示哪个；单节点失败标红但不中断整条链
  function applyEvent(e: OrchestrateEvent, t: Msg) {
    const steps = t.thinking!.steps
    if (e.type === 'plan' && e.steps) {
      e.steps.forEach((n, i) => stepOf(steps, n, e.keys?.[i]))
    } else if (e.type === 'agent_start' && e.agent) {
      stepOf(steps, e.agent, e.id, e.rewrite).status = 'running'
    } else if (e.type === 'agent_done' && e.agent) {
      const s = stepOf(steps, e.agent, e.id, e.rewrite)
      s.status = 'done'
      s.output = e.output || ''
    } else if (e.type === 'agent_error' && e.agent) {
      const s = stepOf(steps, e.agent, e.id, e.rewrite)
      s.status = 'failed'
      s.output = e.error || e.output || '节点失败'
    } else if (e.type === 'complete') {
      t.thinking!.status = 'done'
      if (e.output) {
        // 直答（单 Agent）也走这条：agent 以事件里的为准，别一律署名主 Agent
        messages.value.push({ role: 'assistant', text: e.output, agent: e.agent || 'supervisor' })
      }
    } else if (e.type === 'pending_commit' && e.count) {
      pendingCommit.value = { count: e.count, records: e.records }
      t.thinking!.status = 'done'
    } else if (e.type === 'error') {
      // error 事件带 message（如「编排失败：DeepSeek 超时」）。以前只把 thinking 标 done，
      // 用户看到的是「转圈停了 + 页面空白」，属于无感知失败——这里把原因说出来。
      t.thinking!.status = 'done'
      messages.value.push({
        role: 'assistant',
        text: e.message || '编排失败，请稍后重试',
        agent: 'supervisor',
      })
    }
  }

  // ---------- 主路径：真实时 SSE（不再「后端全跑完 → 前端 90ms 假回放」） ----------
  /**
   * 跑一条 SSE 对话流。
   *
   * 时间轴**惰性创建**：只有真的出现 plan（带步骤）或 agent 事件才建协作卡片。
   * 直答（教练一句话回答）不该出现一张「0 步 · 正在拆解」的空卡片——这正是
   * 旧实现的观感问题：卡片在事件回放前就建好了，`plan` 还没到，步数就是 0。
   *
   * @returns ok=是否正常收到 complete；sawEvent=途中是否已渲染过内容
   *          （已渲染过就不该再走一次性接口，否则答案会重复出现两条）
   */
  function runStream(text: string): Promise<{ ok: boolean; sawEvent: boolean }> {
    pendingCommit.value = null
    return new Promise((resolve) => {
      let trace: Msg | null = null
      let settled = false
      const finish = (r: { ok: boolean; sawEvent: boolean }) => {
        if (settled) return
        settled = true
        resolve(r)
      }
      chatStream(
        text,
        (e) => {
          const isStep =
            (e.type === 'plan' && !!e.steps && e.steps.length > 0) ||
            e.type === 'agent_start' ||
            e.type === 'agent_done' ||
            e.type === 'agent_error'
          if (!trace && isStep) {
            trace = pushThinking()
            orchestrating.value = true
          }
          if (trace) {
            applyEvent(e, trace)
          } else if (e.type === 'complete') {
            messages.value.push({
              role: 'assistant',
              text: e.output ?? '(无回复)',
              agent: e.agent || 'supervisor',
            })
          } else if (e.type === 'pending_commit' && e.count) {
            pendingCommit.value = { count: e.count, records: e.records }
          } else if (e.type === 'error') {
            messages.value.push({
              role: 'assistant',
              text: e.message || '处理失败，请稍后重试',
              agent: 'supervisor',
            })
          }
          if (e.type === 'complete' || e.type === 'error') {
            orchestrating.value = false
            finish({ ok: e.type === 'complete', sawEvent: true })
          }
        },
        () => {
          // 连接断在 complete 之前：把已建的时间轴收尾（否则会永久停在「拆解中」）
          if (trace) trace.thinking!.status = 'done'
          orchestrating.value = false
          finish({ ok: false, sawEvent: !!trace })
        },
      )
    })
  }

  // ---------- 发消息（后端返回 events 时自动升级为编排展示） ----------
  async function send(text: string) {
    const t = text.trim()
    if (!t || busy.value) return
    messages.value.push({ role: 'user', text: t })
    if (messages.value.length === 1) opts.onFirstMessage?.(t)

    busy.value = true
    try {
      const res = await runStream(t)
      if (res.ok) return
      if (res.sawEvent) {
        // 流中途断了，但已经渲染过产出：只补一句提示，不重发请求（重发会得到两份答案）
        messages.value.push({
          role: 'assistant',
          text: '（连接中断，以上为已产出的部分。可重试一次。）',
          agent: 'supervisor',
        })
        return
      }
      // 一点事件都没收到（网关未起 / 代理掐断）→ 降级回一次性接口，别让用户空手
      const data = await sendChat(t)
      if (data.events && data.events.length) {
        const trace = pushThinking()
        for (const e of data.events) applyEvent(e, trace)
      } else {
        messages.value.push({
          role: 'assistant',
          text: data.output ?? data.reply ?? '(无回复)',
          agent: data.agent,
        })
      }
    } catch (e) {
      messages.value.push({ role: 'assistant', text: '请求失败：' + String(e) })
    } finally {
      busy.value = false
      loadProfile() // 对话可能触发记忆写入，刷新右下角用户画像
    }
  }

  /** 手动开启「深度分析」模式：强制走完整三 Agent 协作（Coach ⇄ Tools → Planner → Reviewer） */
  function orchestrateNow(inputText: string) {
    if (orchestrating.value) return
    const msg = (inputText || '').trim() || '请帮我生成本周的个人训练周报'
    messages.value.push({ role: 'user', text: '【深度分析】' + msg })
    if (messages.value.length === 1) opts.onFirstMessage?.(msg)
    orchestrating.value = true
    pendingCommit.value = null
    const trace = pushThinking()
    orchestrate(msg, (e) => {
      applyEvent(e, trace)
      if (e.type === 'complete' || e.type === 'error') {
        orchestrating.value = false
        loadProfile()
      }
    })
  }

  // ---------- 截图导入（本地 OCR） ----------
  async function importFile(file: File) {
    if (!file.type.startsWith('image/')) return
    uploading.value = true
    messages.value.push({ role: 'user', text: '[图片] ' + file.name })
    try {
      const res: any = await importImage(file)
      if (res && res.ok && res.saved) {
        const d = res.data || {}
        let summary = '已导入一条训练记录'
        if (d.type === 'run') summary = `已导入跑步：${d.distance_km} km / ${d.duration_min} 分`
        else if (d.type === 'strength') summary = `已导入力量训练（${(d.exercises || []).length} 个动作）`
        messages.value.push({ role: 'assistant', text: '[已导入] ' + summary })
      } else if (res && res.ok && res.staged) {
        // 后端已改成「先暂存、确认后入库」：saved 恒为 false，成功信号是 staged。
        // 以前只认 res.saved，于是每次导入都掉进下面的「导入失败」分支——
        // 后端明明有待确认记录，用户却只看到失败、也找不到入库入口（闭环断在中间）。
        const d = res.data || {}
        let summary = '一条训练记录'
        if (d.type === 'run') summary = `跑步：${d.distance_km} km / ${d.duration_min} 分`
        else if (d.type === 'strength') summary = `力量训练（${(d.exercises || []).length} 个动作）`
        // 累加而不是覆盖：连传两张截图时，后一张不能把前一张的待确认记录顶掉
        // （否则卡片只报 1 条，另一条留在服务端、再也提交不了）。
        const prev = pendingCommit.value?.records || []
        const merged = prev.concat(res.staged_records || [])
        pendingCommit.value = { count: merged.length, records: merged }
        messages.value.push({
          role: 'assistant',
          text: `[已解析，待确认] ${summary}\n还没有入库：请核对下方「待确认训练记录」，无误后再点确认。`,
        })
      } else if (res && res.ok) {
        // 解析成功但没能进待确认队列（类型不认识 / 力量动作列表为空）
        messages.value.push({
          role: 'assistant',
          text: '[未入库] ' + (res.save_error || '已解析出内容，但不属于可入库的训练记录类型'),
        })
      } else if (res && res.raw) {
        messages.value.push({
          role: 'assistant',
          text: '未能识别结构化训练数据。OCR 原文：\n' + String(res.raw).slice(0, 300),
        })
      } else {
        messages.value.push({ role: 'assistant', text: '[导入失败] ' + (res?.error || '未知错误') })
      }
    } catch (e) {
      messages.value.push({ role: 'assistant', text: '请求失败：' + String(e) })
    } finally {
      uploading.value = false
    }
  }

  // ---------- 暂存记录确认入库 ----------
  async function commit() {
    const recs = pendingCommit.value?.records
    try {
      const r = await commitRecords(recs?.length ? recs : undefined)
      messages.value.push({ role: 'assistant', text: r.msg || '已处理', agent: 'supervisor' })
      // 后端落库失败时返回 ok:false + kept:true（暂存记录仍留在服务端）——
      // 此时别把待确认卡片收掉，否则记录虽在、用户却找不到重试入口。
      if (r.kept) return
    } catch (e) {
      messages.value.push({ role: 'assistant', text: '确认失败：' + String(e), agent: 'supervisor' })
    }
    pendingCommit.value = null
  }

  function dismissCommit() {
    pendingCommit.value = null
  }

  return {
    busy,
    uploading,
    orchestrating,
    conn,
    connText,
    pendingCommit,
    profile,
    refreshConn,
    loadProfile,
    send,
    orchestrateNow,
    importFile,
    commit,
    dismissCommit,
  }
}
