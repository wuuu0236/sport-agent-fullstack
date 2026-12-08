<template>
  <header class="hd">
    <button
      type="button"
      class="pane-btn"
      :class="{ active: sessionsOpen }"
      :title="sessionsOpen ? '收起会话列表' : '展开会话列表'"
      @click="emit('toggleSessions')"
    >
      <span v-html="SIDEBAR_ICON" />
    </button>

    <span class="ava">
      <span v-html="COACH_ICON" />
      <i class="live" :class="conn" />
    </span>
    <div class="who">
      <h1 class="name">谭成义 <span class="role">· 训练助理</span></h1>
      <p class="stat">
        <StatusDot :status="conn" />
        <span class="txt">{{ connText }}</span>
      </p>
    </div>

    <div class="right">
      <AppPill class="local-pill" tone="ok" size="sm" :outline="true">
        <span class="dot-local" />本地优先
      </AppPill>
      <button
        type="button"
        class="pane-pill"
        :class="{ active: profileOpen }"
        :title="profileOpen ? '收起用户画像' : '展开用户画像'"
        @click="emit('toggleProfile')"
      >
        <span class="p-ico" v-html="PROFILE_ICON" />
        <span>画像</span>
        <span v-if="profileCount" class="badge num">{{ profileCount }}</span>
      </button>
    </div>
  </header>
</template>

<script setup lang="ts">
import StatusDot from '../ui/StatusDot.vue'
import AppPill from '../ui/AppPill.vue'

withDefaults(
  defineProps<{
    conn: 'checking' | 'ok' | 'err'
    connText: string
    sessionsOpen?: boolean
    profileOpen?: boolean
    profileCount?: number
  }>(),
  { sessionsOpen: true, profileOpen: true, profileCount: 0 },
)

const emit = defineEmits<{
  toggleSessions: []
  toggleProfile: []
}>()

const STROKE =
  'fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round"'
const COACH_ICON = `<svg viewBox="0 0 24 24" ${STROKE}><path d="M5 8.5c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2v7c0 1.1-.9 2-2 2H7c-1.1 0-2-.9-2-2z"/><path d="M6.5 6V5a1.5 1.5 0 0 1 1.5-1.5h8A1.5 1.5 0 0 1 17.5 5v1"/><path d="M9 13.5h6"/></svg>`
const SIDEBAR_ICON = `<svg viewBox="0 0 24 24" ${STROKE}><rect x="3.5" y="4.5" width="17" height="15" rx="2.5"/><path d="M9.5 4.5v15"/></svg>`
const PROFILE_ICON = `<svg viewBox="0 0 24 24" ${STROKE}><circle cx="12" cy="8.5" r="3.2"/><path d="M5.5 19.2c1.2-3 3.7-4.5 6.5-4.5s5.3 1.5 6.5 4.5"/></svg>`
</script>

<style scoped>
.hd {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 12px 0 14px;
  border-bottom: 1px solid var(--line);
  margin-bottom: var(--sp-4);
}
.pane-btn {
  width: 32px;
  height: 32px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: var(--r-sm);
  color: var(--ink-3);
  border: 1px solid var(--line);
  background: var(--surface-2);
  transition: color var(--t-fast) var(--ease-out), border-color var(--t-fast) var(--ease-out),
    background var(--t-fast) var(--ease-out);
}
.pane-btn:hover {
  color: var(--ink);
  border-color: var(--line-3);
  background: var(--surface-3);
}
.pane-btn.active {
  color: var(--accent-hi);
  border-color: color-mix(in srgb, var(--accent) 40%, transparent);
  background: color-mix(in srgb, var(--accent) 10%, var(--surface-2));
}
.pane-btn :deep(svg) {
  width: 15px;
  height: 15px;
}

.ava {
  position: relative;
  width: 36px;
  height: 36px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: var(--r-md);
  color: var(--coach-ink);
  background: linear-gradient(180deg, rgba(255, 100, 48, 0.2), rgba(255, 100, 48, 0.06));
  border: 1px solid rgba(255, 100, 48, 0.32);
  box-shadow: var(--hairline-top);
}
.ava :deep(svg) {
  width: 19px;
  height: 19px;
}
.live {
  position: absolute;
  right: -2px;
  bottom: -2px;
  width: 10px;
  height: 10px;
  border-radius: 50%;
  border: 2px solid var(--surface-0);
  background: var(--ink-4);
}
.live.ok {
  background: var(--ok);
}
.live.err {
  background: var(--danger);
}
.live.checking {
  background: var(--warn);
  animation: breathe 1.4s var(--ease-out) infinite;
}

.who {
  min-width: 0;
}
.name {
  font-size: var(--fs-md);
  font-weight: var(--fw-semi);
  color: var(--ink);
  letter-spacing: -0.01em;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.role {
  font-size: var(--fs-xs);
  font-weight: var(--fw-normal);
  color: var(--ink-3);
}
.stat {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 2px;
}
.txt {
  font-size: var(--fs-2xs);
  color: var(--ink-4);
}

.right {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 8px;
  flex: none;
}
.dot-local {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: currentColor;
}
.pane-pill {
  height: 30px;
  padding: 0 10px;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  white-space: nowrap;
  border-radius: var(--r-full);
  font-size: var(--fs-xs);
  color: var(--ink-3);
  border: 1px solid var(--line);
  background: var(--surface-2);
  transition: color var(--t-fast) var(--ease-out), border-color var(--t-fast) var(--ease-out),
    background var(--t-fast) var(--ease-out);
}
.pane-pill:hover {
  color: var(--ink);
  border-color: var(--line-3);
  background: var(--surface-3);
}
.pane-pill.active {
  color: var(--accent-hi);
  border-color: color-mix(in srgb, var(--accent) 42%, transparent);
  background: color-mix(in srgb, var(--accent) 12%, var(--surface-2));
}
.p-ico {
  display: inline-flex;
}
.p-ico :deep(svg) {
  width: 14px;
  height: 14px;
}
.badge {
  min-width: 17px;
  height: 17px;
  padding: 0 5px;
  border-radius: var(--r-full);
  display: inline-grid;
  place-items: center;
  font-size: 10.5px;
  background: var(--surface-4);
  color: var(--ink-2);
}
.pane-pill.active .badge {
  background: color-mix(in srgb, var(--accent) 26%, transparent);
  color: var(--accent-hi);
}

@media (max-width: 720px) {
  .local-pill {
    display: none;
  }
}
</style>
