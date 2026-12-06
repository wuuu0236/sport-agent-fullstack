import axios from 'axios'

const http = axios.create({ baseURL: '/api' })

export interface ChatResp {
  agent?: string
  output?: string
  reply?: string
  mode?: string
  events?: OrchestrateEvent[]
}

export interface OrchestrateEvent {
  type:
    | 'start'
    | 'plan'
    | 'agent_start'
    | 'agent_done'
    | 'agent_error'
    | 'complete'
    | 'pending_commit'
    | 'error'
  agent?: string
  /** 稳定步骤 id（s1 / s2 / review / s2:rewrite）。前端按它建节点，不按 agent 名—— 
   *  否则 reviewer 之后的「planner 重写」会覆盖原 planner 节点，时间轴上整段消失。 */
  id?: string
  /** plan 事件携带：与 steps 等长的步骤 id 列表 */
  keys?: string[]
  /** 该步是「按评审意见重写」，UI 需要与普通派发区分开 */
  rewrite?: boolean
  step?: number
  total?: number
  output?: string
  final?: boolean
  status?: string
  message?: string
  error?: string
  steps?: string[]
  count?: number
  records?: any[]
}

// 发一条消息给后端（Spring Boot /api/chat），后端透传到 Python agent-service
export async function sendChat(message: string): Promise<ChatResp> {
  const { data } = await http.post('/chat', { message })
  return data
}

// 健康检查：前端连接状态灯用
export async function checkHealth(): Promise<{ status: string }> {
  const { data } = await http.get('/health')
  return data
}

// 上传训练截图：multipart 发给 /api/import-image，后端转 base64 透传到 Python 做本地 OCR 落库
export async function importImage(file: File): Promise<any> {
  const form = new FormData()
  form.append('file', file)
  const { data } = await http.post('/import-image', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
  })
  return data
}

// 最近训练记录：经 Vite 代理 /agent 直连 Python agent-service 的 /sessions（只读展示）
export async function getSessions(limit = 12): Promise<{ sessions: any[] }> {
  const resp = await fetch(`/agent/sessions?limit=${limit}`)
  if (!resp.ok) throw new Error('sessions fetch failed')
  return await resp.json()
}

// 长期记忆：USER（关于用户）/ MEMORY（助理笔记），工作台「记忆」模块 + 对话页画像面板用。
// 每条带稳定主键 id（SQLite entries.id）：删除按 id 精确删，不受同文/包含关系条目干扰。
export interface MemoryEntry {
  id: number
  text: string
}

export async function getMemory(): Promise<{
  user: MemoryEntry[]
  memory: MemoryEntry[]
  snapshot: string
}> {
  const resp = await fetch(`/agent/memory`)
  if (!resp.ok) throw new Error('memory fetch failed')
  return await resp.json()
}

// 删除一条长期记忆（对话页「用户画像」面板的删除入口）。
// 传 /memory 返回的稳定 id，后端按主键精确删——比旧的「子串匹配删第一条」不会误删。
export async function forgetMemoryById(id: number): Promise<{ ok: boolean; msg?: string }> {
  const resp = await fetch(`/agent/memory/forget`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ id }),
  })
  if (!resp.ok) throw new Error('memory forget failed')
  return await resp.json()
}

// 训练计划：当前计划 + 备选方案 + 待确认计划
export interface PlanData {
  id: string
  name: string
  goal: string
  phase?: string
  cycleMeta?: string
  countdown?: string
  nutrition?: string
  notes?: string | string[]
  content?: string
  days?: PlanDay[]
  createdAt?: string
  updatedAt?: string
}
export interface PlanDay {
  date: string
  weekday: string
  items: { name: string; detail: string }[]
  focus: string
  rest: boolean
}
export interface PlansResp {
  activeId: string | null
  pending: PlanData | null
  plans: PlanData[]
}
export async function getPlans(): Promise<PlansResp> {
  const resp = await fetch(`/agent/plan`)
  if (!resp.ok) throw new Error('plan fetch failed')
  return await resp.json()
}
export async function applyPlan(action: 'replace' | 'add'): Promise<{ ok: boolean; msg?: string; active?: PlanData }> {
  const resp = await fetch(`/agent/plan/apply`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action }),
  })
  if (!resp.ok) throw new Error('plan apply failed')
  return await resp.json()
}
export async function generatePlan(goal: string): Promise<{ ok: boolean; pending: PlanData }> {
  const resp = await fetch(`/agent/plan/generate`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ goal }),
  })
  if (!resp.ok) throw new Error('plan generate failed')
  return await resp.json()
}
export async function switchPlan(id: string): Promise<{ ok: boolean; msg?: string; active?: PlanData }> {
  const resp = await fetch(`/agent/plan/switch`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ id }),
  })
  if (!resp.ok) throw new Error('plan switch failed')
  return await resp.json()
}
export async function deletePlan(id: string): Promise<{ ok: boolean; msg?: string }> {
  const resp = await fetch(`/agent/plan/delete`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ id }),
  })
  if (!resp.ok) throw new Error('plan delete failed')
  return await resp.json()
}
export async function discardPending(): Promise<{ ok: boolean; msg?: string }> {
  const resp = await fetch(`/agent/plan/discard`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({}),
  })
  if (!resp.ok) throw new Error('plan discard failed')
  return await resp.json()
}

// 确认暂存记录入库（主 Agent 编排后用户点「确认」→ 后端 /commit 落库）
export async function commitRecords(
  records?: any[],
): Promise<{ ok: boolean; msg?: string; kept?: boolean }> {
  const { data } = await http.post('/commit', records ? { records } : {})
  return data
}

// 多 Agent 编排流水线（SSE）：用 EventSource(GET) 订阅后端 /api/orchestrate 推送的状态事件。
// 每个事件通过 onEvent 回调实时传回，用于前端 Agent 协作链路看板。
/**
 * 主对话的 SSE 版本：/api/chat/stream，事件真的边跑边到。
 *
 * 与 `sendChat`（一次性 JSON）的区别：不再等后端把整条编排跑完才回放，
 * 「拆解 / 派发 / 评审」走到哪一步，看板就刷到哪一步；直答只有一个 complete。
 *
 * 收尾必须自己 close：EventSource 在连接结束后会**自动重连**——不 close
 * 就会把整条请求重跑一遍（重复扣 token、答案重复出现）。
 * 但**不能在 complete 时立刻 close**：编排在 complete 之后还会发 pending_commit
 * （待确认入库卡片），提前断开等于把「记录已暂存」这条回执吞掉。
 * 所以策略是：complete/error 只记「已收尾」，等服务端真正关闭连接（onerror）
 * 时再 close；此时 onerror 是正常收尾，不当失败上报。
 *
 * @param onFail 在 complete/error 之前就断了（网关没起 / 代理掐断）时回调，
 *               调用方据此降级回 `sendChat`，避免用户看到「转圈后什么都没有」。
 */
export function chatStream(
  message: string,
  onEvent: (e: OrchestrateEvent) => void,
  onFail?: (reason: string) => void,
): void {
  const url = `/api/chat/stream?message=${encodeURIComponent(message)}`
  const es = new EventSource(url)
  let closed = false
  let terminal = false
  es.onmessage = (ev) => {
    let data: OrchestrateEvent
    try {
      data = JSON.parse(ev.data) as OrchestrateEvent
    } catch {
      return
    }
    onEvent(data)
    if (data.type === 'complete' || data.type === 'error') terminal = true
  }
  es.onerror = () => {
    if (closed) return
    closed = true
    es.close()
    if (terminal) return // 服务端正常收尾后的断开
    onFail?.('SSE 连接中断')
  }
}

export function orchestrate(message: string, onEvent: (e: OrchestrateEvent) => void): void {
  const url = `/api/orchestrate?message=${encodeURIComponent(message)}`
  const es = new EventSource(url)
  es.onmessage = (ev) => {
    let data: OrchestrateEvent
    try {
      data = JSON.parse(ev.data) as OrchestrateEvent
    } catch {
      return
    }
    onEvent(data)
    if (data.type === 'complete' || data.type === 'error') es.close()
  }
  es.onerror = () => {
    onEvent({ type: 'error', message: '编排连接中断' })
    es.close()
  }
}
