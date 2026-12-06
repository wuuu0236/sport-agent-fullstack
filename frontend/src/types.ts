// 共享类型
export interface ThinkingStep {
  name: string
  label: string
  status: 'idle' | 'running' | 'done' | 'failed'
  output?: string
  /** 稳定步骤 id（来自后端事件的 id / keys）；没有则回退按 name 去重，兼容旧事件 */
  key?: string
}

export interface Msg {
  role: 'user' | 'assistant' | 'thinking'
  text?: string
  agent?: string
  thinking?: {
    steps: ThinkingStep[]
    status: 'running' | 'done'
  }
}
