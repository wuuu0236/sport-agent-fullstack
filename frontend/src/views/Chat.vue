<template>
  <div
    class="chat-module"
    @dragover.prevent="onDragEnter"
    @dragleave.prevent="onDragLeave"
    @drop.prevent="onDrop"
  >
    <!-- 窄屏抽屉遮罩 -->
    <div
      v-if="hasOverlayDrawer"
      class="drawer-veil"
      @click="closeOverlayDrawers"
    />

    <!-- 左：会话列表（宽屏常驻，窄屏抽屉） -->
    <div
      v-if="showSessions"
      class="side-wrap left-wrap"
      :class="{ drawer: isNarrowLeft }"
    >
      <SessionList
        :sessions="sessions"
        :currentId="currentId"
        @new="onNewSession"
        @select="onSelectSession"
        @delete="remove"
      />
    </div>

    <!-- 中：会话主区 -->
    <main class="col">
      <div ref="scrollRef" class="scroll">
        <div class="inner">
          <ChatHeader
            :conn="conn"
            :connText="connText"
            :sessionsOpen="showSessions"
            :profileOpen="showProfile"
            :profileCount="profile.length"
            @toggleSessions="toggleSessions"
            @toggleProfile="toggleProfile"
          />

          <!-- 空会话：铁馆工作室欢迎态 + 四场景卡片 -->
          <section v-if="!messages.length" class="welcome">
            <span class="w-badge">
              <i class="w-dot" />
              <span>Coach · Planner · Reviewer 轻量三 Agent 引擎</span>
            </span>
            <div class="w-hero">
              <span class="w-ava" v-html="COACH_ICON" />
              <div>
                <h2 class="w-title">今天练什么？</h2>
                <p class="w-desc">
                  我是谭成义。宁轻勿糊，把动作和负荷讲透——日常问答秒回，查数据自动并行，排计划与伤痛强制安全评审。
                </p>
              </div>
            </div>

            <div class="chips">
              <button
                v-for="s in SUGGESTIONS"
                :key="s.text"
                class="chip"
                :style="{ '--chip-hue': s.hue }"
                @click="send(s.text)"
              >
                <div class="c-top">
                  <span class="c-ico" v-html="s.icon" />
                  <span class="c-tag">{{ s.tag }}</span>
                </div>
                <span class="c-tx">{{ s.text }}</span>
              </button>
            </div>
          </section>

          <!-- 消息流 -->
          <div v-else class="stream">
            <MessageBubble v-for="(m, i) in messages" :key="i" :msg="m" />
            <PendingCommitCard
              v-if="pendingCommit"
              :count="pendingCommit.count"
              :records="pendingCommit.records"
              @confirm="commit"
              @dismiss="dismissCommit"
            />
          </div>
        </div>
      </div>

      <!-- 底部输入区 -->
      <div class="dock">
        <div class="dock-inner">
          <ChatComposer
            :busy="busy || uploading"
            :orchestrating="orchestrating"
            :placeholder="
              uploading ? '正在本地 OCR 识别截图…' : '记录训练、问动作、查 ACWR 负荷，或让我排周期计划…'
            "
            @send="send"
            @orchestrate="orchestrateNow"
            @pickFile="pickFile"
            @pasteImage="handleImage"
          />
          <p class="foot-hint">
            本地优先：训练记录、长期记忆与截图 OCR 全部在本机运行，不上传第三方
          </p>
        </div>
      </div>

      <DropOverlay :active="dragging" />
    </main>

    <!-- 右：用户画像（宽屏常驻，窄屏抽屉） -->
    <div
      v-if="showProfile"
      class="side-wrap right-wrap"
      :class="{ drawer: isNarrowRight }"
    >
      <ProfilePanel :entries="profile" @reload="loadProfile" />
    </div>

    <input ref="fileInput" type="file" accept="image/*" hidden @change="onFileChange" />
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import SessionList from '../components/chat/SessionList.vue'
import ChatHeader from '../components/chat/ChatHeader.vue'
import MessageBubble from '../components/chat/MessageBubble.vue'
import ChatComposer from '../components/chat/ChatComposer.vue'
import ProfilePanel from '../components/chat/ProfilePanel.vue'
import PendingCommitCard from '../components/chat/PendingCommitCard.vue'
import DropOverlay from '../components/chat/DropOverlay.vue'
import { useSessions } from '../composables/useSessions'
import { useAgentChat } from '../composables/useAgentChat'

const { sessions, currentId, messages, ensure, createNew, select, remove, renameCurrent } =
  useSessions()

const {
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
} = useAgentChat({
  messages,
  onFirstMessage: (text) => renameCurrent(text),
})

// ---------- 响应式侧栏管理：防止中等/窄窗口挤压中间对话区 ----------
const vw = ref(typeof window !== 'undefined' ? window.innerWidth : 1440)
const isNarrowRight = computed(() => vw.value < 1260)
const isNarrowLeft = computed(() => vw.value < 960)

const showSessions = ref(vw.value >= 960)
const showProfile = ref(vw.value >= 1260)

const hasOverlayDrawer = computed(
  () => (showSessions.value && isNarrowLeft.value) || (showProfile.value && isNarrowRight.value),
)

function onResize() {
  const prevNarrowL = vw.value < 960
  const prevNarrowR = vw.value < 1260
  vw.value = window.innerWidth
  // 跨过断点时自动收纳/展开，尊重宽屏常驻与窄屏主舞台优先
  if (!prevNarrowR && isNarrowRight.value) showProfile.value = false
  if (prevNarrowR && !isNarrowRight.value) showProfile.value = true
  if (!prevNarrowL && isNarrowLeft.value) showSessions.value = false
  if (prevNarrowL && !isNarrowLeft.value) showSessions.value = true
}

function toggleSessions() {
  showSessions.value = !showSessions.value
  if (showSessions.value && isNarrowRight.value) showProfile.value = false
}

function toggleProfile() {
  showProfile.value = !showProfile.value
  if (showProfile.value && isNarrowLeft.value) showSessions.value = false
}

function closeOverlayDrawers() {
  if (isNarrowLeft.value) showSessions.value = false
  if (isNarrowRight.value) showProfile.value = false
}

function onNewSession() {
  createNew()
  if (isNarrowLeft.value) showSessions.value = false
}

function onSelectSession(id: string) {
  select(id)
  if (isNarrowLeft.value) showSessions.value = false
}

const STROKE =
  'fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round"'
const COACH_ICON = `<svg viewBox="0 0 24 24" ${STROKE}><path d="M5 8.5c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2v7c0 1.1-.9 2-2 2H7c-1.1 0-2-.9-2-2z"/><path d="M6.5 6V5a1.5 1.5 0 0 1 1.5-1.5h8A1.5 1.5 0 0 1 17.5 5v1"/><path d="M9 13.5h6"/></svg>`

// 推荐提问：直观对应四档协作链路（暂存录入 / 三 Agent 周报 / 伤痛安全评审 / 并行负荷分析）
const SUGGESTIONS = [
  {
    tag: '记录 · 两段暂存',
    hue: '#29cf86',
    text: '记录一下今天卧推 4 组 × 8 次，60 公斤',
    icon: `<svg viewBox="0 0 24 24" ${STROKE}><path d="M5 4.6h14v14.8H5z"/><path d="M8.6 9.2h6.8M8.6 12.6h6.8M8.6 16h3.8"/></svg>`,
  },
  {
    tag: '三 Agent · 周报',
    hue: '#9d7bff',
    text: '帮我生成本周训练周报',
    icon: `<svg viewBox="0 0 24 24" ${STROKE}><path d="M6 4.4h9l3.6 3.6v11.6H6z"/><path d="M14.4 4.4V8h3.6M9 12.4h6M9 15.6h4"/></svg>`,
  },
  {
    tag: '安全评审 · 康复',
    hue: '#ff5852',
    text: '我最近膝盖有点疼，查下最近负荷，给下周康复调整方案',
    icon: `<svg viewBox="0 0 24 24" ${STROKE}><path d="M12 4.6 20 18.8H4z"/><path d="M12 10v3.4M12 16.2v.2"/></svg>`,
  },
  {
    tag: '并行工具 · 负荷',
    hue: '#1ed6b5',
    text: '对比上个月和这个月的跑步数据，顺便看下我的 ACWR 负荷',
    icon: `<svg viewBox="0 0 24 24" ${STROKE}><path d="M4 19V11M9.3 19V6M14.7 19v-5M20 19V9"/></svg>`,
  },
]

const scrollRef = ref<HTMLElement | null>(null)
watch(
  () => [messages.value.length, JSON.stringify(messages.value.at(-1)?.thinking?.steps ?? [])],
  async () => {
    await nextTick()
    const el = scrollRef.value
    if (el) el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' })
  },
)

const fileInput = ref<HTMLInputElement | null>(null)
function pickFile() {
  fileInput.value?.click()
}
function onFileChange(e: Event) {
  const f = (e.target as HTMLInputElement).files?.[0]
  ;(e.target as HTMLInputElement).value = ''
  if (f) handleImage(f)
}
function handleImage(file: File) {
  importFile(file)
}

const dragging = ref(false)
let dragDepth = 0
function onDragEnter(e: DragEvent) {
  if (!e.dataTransfer?.types?.includes('Files')) return
  dragDepth++
  dragging.value = true
}
function onDragLeave() {
  dragDepth = Math.max(0, dragDepth - 1)
  if (!dragDepth) dragging.value = false
}
function onDrop(e: DragEvent) {
  dragDepth = 0
  dragging.value = false
  const f = e.dataTransfer?.files?.[0]
  if (f) handleImage(f)
}

onMounted(() => {
  ensure()
  refreshConn()
  loadProfile()
  window.addEventListener('resize', onResize)
})

onBeforeUnmount(() => {
  window.removeEventListener('resize', onResize)
})
</script>

<style scoped>
.chat-module {
  position: relative;
  display: flex;
  flex: 1;
  min-width: 0;
  height: 100vh;
  overflow: hidden;
}

.drawer-veil {
  position: absolute;
  inset: 0;
  z-index: 25;
  background: var(--veil);
  backdrop-filter: blur(2px);
}

.side-wrap {
  flex: none;
  height: 100vh;
}
.side-wrap.drawer {
  position: absolute;
  top: 0;
  bottom: 0;
  z-index: 30;
  box-shadow: var(--shadow-3);
}
.left-wrap.drawer {
  left: 0;
}
.right-wrap.drawer {
  right: 0;
}

.col {
  position: relative;
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  height: 100vh;
}
.scroll {
  flex: 1;
  overflow-y: auto;
  scroll-behavior: smooth;
}
.inner {
  width: 100%;
  max-width: var(--content-max);
  margin: 0 auto;
  padding: 0 var(--sp-5) var(--sp-4);
  display: flex;
  flex-direction: column;
  min-height: 100%;
}

/* ---------- 欢迎态 ---------- */
.welcome {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: var(--sp-5) 0 var(--sp-7);
  animation: fade-up var(--t-slow) var(--ease-out) both;
}

.w-badge {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 5px 12px;
  border-radius: var(--r-full);
  font-size: var(--fs-2xs);
  color: var(--ink-2);
  background: color-mix(in srgb, var(--surface-2) 90%, transparent);
  border: 1px solid var(--line-2);
  box-shadow: var(--hairline-top);
  margin-bottom: var(--sp-5);
}
.w-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--accent);
  box-shadow: 0 0 10px var(--accent);
}

.w-hero {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  gap: var(--sp-3);
}
.w-ava {
  width: 56px;
  height: 56px;
  display: grid;
  place-items: center;
  border-radius: 18px;
  color: var(--coach-ink);
  background: linear-gradient(160deg, rgba(255, 100, 48, 0.24), rgba(255, 100, 48, 0.06));
  border: 1px solid rgba(255, 100, 48, 0.36);
  box-shadow: var(--hairline-top), 0 14px 32px -14px rgba(255, 100, 48, 0.65);
}
.w-ava :deep(svg) {
  width: 28px;
  height: 28px;
}
.w-title {
  font-size: var(--fs-xl);
  font-weight: var(--fw-bold);
  letter-spacing: -0.025em;
  background: var(--hero-ink-grad);
  -webkit-background-clip: text;
  background-clip: text;
  -webkit-text-fill-color: transparent;
}
.w-desc {
  margin-top: 8px;
  max-width: 510px;
  font-size: var(--fs-sm);
  color: var(--ink-3);
  line-height: var(--lh-loose);
}

.chips {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
  margin-top: var(--sp-6);
  width: 100%;
  max-width: 640px;
}
@media (max-width: 640px) {
  .chips {
    grid-template-columns: 1fr;
  }
}
.chip {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 8px;
  padding: 13px 15px;
  border-radius: var(--r-md);
  background: color-mix(in srgb, var(--surface-2) 86%, transparent);
  border: 1px solid var(--line);
  box-shadow: var(--hairline-top);
  color: var(--ink-2);
  text-align: left;
  transition: transform var(--t-base) var(--ease-out),
    border-color var(--t-base) var(--ease-out),
    background var(--t-base) var(--ease-out),
    box-shadow var(--t-base) var(--ease-out);
}
.chip:hover {
  transform: translateY(-2px);
  border-color: color-mix(in srgb, var(--chip-hue, var(--accent)) 45%, transparent);
  background: color-mix(in srgb, var(--chip-hue, var(--accent)) 6%, var(--surface-3));
  box-shadow: var(--hairline-top), var(--shadow-2);
  color: var(--ink);
}
.c-top {
  display: flex;
  align-items: center;
  gap: 7px;
}
.c-ico {
  width: 15px;
  height: 15px;
  flex: none;
  color: var(--chip-hue, var(--accent));
  display: inline-flex;
}
.c-ico :deep(svg) {
  width: 100%;
  height: 100%;
}
.c-tag {
  font-size: 11px;
  font-weight: var(--fw-semi);
  letter-spacing: 0.02em;
  color: var(--chip-hue, var(--accent));
  padding: 1px 7px;
  border-radius: var(--r-full);
  background: color-mix(in srgb, var(--chip-hue, var(--accent)) 13%, transparent);
}
.c-tx {
  font-size: var(--fs-sm);
  line-height: 1.5;
}

/* ---------- 消息流 ---------- */
.stream {
  display: flex;
  flex-direction: column;
  gap: var(--sp-5);
  padding-top: var(--sp-2);
}

/* ---------- 底部输入区 ---------- */
.dock {
  flex: none;
  padding: 0 var(--sp-5) var(--sp-4);
  background: linear-gradient(
    180deg,
    transparent,
    color-mix(in srgb, var(--surface-0) 90%, transparent) 60%
  );
}
.dock-inner {
  width: 100%;
  max-width: var(--content-max);
  margin: 0 auto;
}
.foot-hint {
  margin-top: 8px;
  text-align: center;
  font-size: var(--fs-2xs);
  color: var(--ink-4);
}
</style>
