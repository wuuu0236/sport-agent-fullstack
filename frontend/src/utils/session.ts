// 会话管理存储层（localStorage）：
//  - sport-sessions:      会话元数据列表 [{id, title, updatedAt, messageCount}]
//  - sport-current-session: 当前会话 id
//  - sport-chat-<id>:      每个会话的消息数组
// 旧版单会话数据（sport-chat-history）首次启动时自动迁移到默认会话。
import type { Msg } from '../types'

export interface SessionMeta {
  id: string
  title: string
  updatedAt: number
  messageCount: number
}

const SESSIONS_KEY = 'sport-sessions'
const CURRENT_KEY = 'sport-current-session'
const LEGACY_KEY = 'sport-chat-history'

function read<T>(key: string, fallback: T): T {
  try {
    const raw = localStorage.getItem(key)
    return raw ? (JSON.parse(raw) as T) : fallback
  } catch {
    return fallback
  }
}

function write(key: string, value: unknown): void {
  try {
    localStorage.setItem(key, JSON.stringify(value))
  } catch {
    /* localStorage 已满/隐私模式等场景忽略 */
  }
}

function genId(): string {
  return Date.now().toString(36) + Math.random().toString(36).slice(2, 8)
}

export function listSessions(): SessionMeta[] {
  return read<SessionMeta[]>(SESSIONS_KEY, [])
}

function saveSessions(list: SessionMeta[]): void {
  write(SESSIONS_KEY, list)
}

export function getCurrentSessionId(): string | null {
  return read<string | null>(CURRENT_KEY, null)
}

export function setCurrentSessionId(id: string): void {
  write(CURRENT_KEY, id)
}

export function createSession(title = '新会话'): SessionMeta {
  const meta: SessionMeta = { id: genId(), title, updatedAt: Date.now(), messageCount: 0 }
  const list = listSessions()
  list.unshift(meta)
  saveSessions(list)
  setCurrentSessionId(meta.id)
  return meta
}

export function deleteSession(id: string): void {
  const list = listSessions().filter((s) => s.id !== id)
  saveSessions(list)
  try {
    localStorage.removeItem(msgKey(id))
  } catch {
    /* ignore */
  }
  if (getCurrentSessionId() === id) setCurrentSessionId(list[0]?.id ?? '')
}

export function renameSession(id: string, title: string): void {
  const list = listSessions()
  const s = list.find((x) => x.id === id)
  if (s) {
    s.title = title.slice(0, 30)
    saveSessions(list)
  }
}

export function touchSession(id: string, messageCount: number): void {
  const list = listSessions()
  const s = list.find((x) => x.id === id)
  if (s) {
    s.updatedAt = Date.now()
    s.messageCount = messageCount
    saveSessions(list)
  }
}

export function msgKey(id: string): string {
  return `sport-chat-${id}`
}

export function loadMessages(id: string): Msg[] {
  return settleThinking(read<Msg[]>(msgKey(id), []))
}

/**
 * 恢复会话时把「还在转圈」的时间轴收尾。
 *
 * 为什么需要：消息是 deep watch 直接落 localStorage 的。事件流一旦被中断
 * （刷新页面 / 切模块 / 关标签 / 网关重启），最后那条 thinking 消息会带着
 * `status='running'`、甚至 `steps=[]` 原样存下来；恢复后没有任何代码会把
 * 它改回 done，于是卡片永久停在「0 步 · 正在拆解与派发…」——看起来像
 * 「多 Agent 根本没跑」，其实早跑完了（甚至答案都已经在下一条消息里）。
 *
 * 收尾口径：卡片置 done；中断时仍在 running 的节点标 failed 并注明「已中断」，
 * 不假装完成（那也是另一种撒谎）。
 */
function settleThinking(list: Msg[]): Msg[] {
  for (const m of list) {
    if (m.role !== 'thinking' || !m.thinking) continue
    if (m.thinking.status !== 'running') continue
    m.thinking.status = 'done'
    for (const s of m.thinking.steps) {
      if (s.status === 'running') {
        s.status = 'failed'
        s.output = s.output || '（中断：未拿到该节点结果）'
      }
    }
  }
  return list
}

export function saveMessages(id: string, msgs: Msg[]): void {
  write(msgKey(id), msgs)
}

// 旧版单会话数据迁移：把 sport-chat-history 迁到「默认会话」
export function migrateLegacyHistory(): string | null {
  const legacy = read<Msg[] | null>(LEGACY_KEY, null)
  if (!legacy || !legacy.length) return null
  // 只在没有任何会话时迁移一次
  if (listSessions().length) return null
  const meta = createSession('历史对话')
  saveMessages(meta.id, legacy)
  try {
    localStorage.removeItem(LEGACY_KEY)
  } catch {
    /* ignore */
  }
  return meta.id
}
