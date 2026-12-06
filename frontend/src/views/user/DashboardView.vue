<template>
  <AppLayout>
    <div class="space-y-6">
      <div v-if="loading && !stats" class="flex items-center justify-center py-12"><LoadingSpinner /></div>
      <UserDashboardStats v-else-if="stats" :stats="stats" :balance="user?.balance || 0" :is-simple="authStore.isSimpleMode" :platform-quotas="platformQuotas" />
      <button v-else-if="statsError" type="button" class="btn btn-secondary" @click="loadStats">{{ t('common.refresh') }}</button>
      <UserDashboardCharts v-model:startDate="startDate" v-model:endDate="endDate" v-model:granularity="granularity" :loading="loadingCharts" :trend="trendData" :models="modelStats" @dateRangeChange="loadCharts" @granularityChange="loadCharts" @refresh="refreshAll" />
      <div class="grid grid-cols-1 gap-6 lg:grid-cols-3">
        <div class="lg:col-span-2"><UserDashboardRecentUsage :data="recentUsage" :loading="loadingUsage" /></div>
        <div class="lg:col-span-1"><UserDashboardQuickActions /></div>
      </div>
    </div>
  </AppLayout>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onBeforeUnmount, defineAsyncComponent } from 'vue'
import { useI18n } from 'vue-i18n'
import { useAuthStore } from '@/stores/auth'
import { usageAPI, type UserDashboardStats as UserStatsType } from '@/api/usage'
import AppLayout from '@/components/layout/AppLayout.vue'
import LoadingSpinner from '@/components/common/LoadingSpinner.vue'
import UserDashboardStats from '@/components/user/dashboard/UserDashboardStats.vue'
import UserDashboardRecentUsage from '@/components/user/dashboard/UserDashboardRecentUsage.vue'
import UserDashboardQuickActions from '@/components/user/dashboard/UserDashboardQuickActions.vue'
import type { UsageLog, TrendDataPoint, ModelStat, PlatformQuotaItem } from '@/types'
import { getMyPlatformQuotas } from '@/api/user'
import { formatDateLocalInput } from '@/utils/format'

const UserDashboardCharts = defineAsyncComponent(() => import('@/components/user/dashboard/UserDashboardCharts.vue'))
const { t } = useI18n()
const authStore = useAuthStore()
const user = computed(() => authStore.user)
const stats = ref<UserStatsType | null>(null)
const statsError = ref(false)
const loading = ref(false)
const loadingUsage = ref(false)
const loadingCharts = ref(false)
const trendData = ref<TrendDataPoint[]>([])
const modelStats = ref<ModelStat[]>([])
const recentUsage = ref<UsageLog[]>([])
const platformQuotas = ref<PlatformQuotaItem[] | null>(null)

const startDate = ref(formatDateLocalInput(new Date(Date.now() - 6 * 86400000)))
const endDate = ref(formatDateLocalInput(new Date()))
const granularity = ref('day')

let chartsRequest: AbortController | undefined
let recentRequest: AbortController | undefined

const loadStats = async () => {
  if (loading.value) return
  loading.value = true
  statsError.value = false
  try {
    stats.value = await usageAPI.getDashboardStats()
  } catch (error) {
    statsError.value = true
    console.error('Failed to load dashboard stats:', error)
  } finally {
    loading.value = false
  }
}

const loadCharts = async () => {
  chartsRequest?.abort()
  const controller = new AbortController()
  chartsRequest = controller
  loadingCharts.value = true
  try {
    const res = await usageAPI.getDashboardSnapshotV2({
      start_date: startDate.value,
      end_date: endDate.value,
      granularity: granularity.value === 'hour' ? 'hour' : 'day',
      include_group_stats: false
    }, { signal: controller.signal })
    if (controller.signal.aborted) return
    trendData.value = res.trend || []
    modelStats.value = res.models || []
  } catch (error) {
    if (!controller.signal.aborted) console.error('Failed to load charts:', error)
  } finally {
    if (chartsRequest === controller) loadingCharts.value = false
  }
}

const loadRecent = async () => {
  recentRequest?.abort()
  const controller = new AbortController()
  recentRequest = controller
  loadingUsage.value = true
  try {
    const res = await usageAPI.query({
      start_date: startDate.value, end_date: endDate.value, page: 1, page_size: 5
    }, { signal: controller.signal })
    if (!controller.signal.aborted) recentUsage.value = res.items
  } catch (error) {
    if (!controller.signal.aborted) console.error('Failed to load recent usage:', error)
  } finally {
    if (recentRequest === controller) loadingUsage.value = false
  }
}
const loadPlatformQuotas = async () => {
  try {
    const data = await getMyPlatformQuotas()
    platformQuotas.value = data.platform_quotas ?? []
  } catch (error) {
    console.warn('Failed to load platform quotas:', error)
    platformQuotas.value = []
  }
}

const refreshAll = () => {
  void loadStats()
  void loadCharts()
  void loadRecent()
  void loadPlatformQuotas()
  void authStore.refreshUser().catch(error => console.warn('Failed to refresh user:', error))
}

onMounted(refreshAll)
onBeforeUnmount(() => {
  chartsRequest?.abort()
  recentRequest?.abort()
})
</script>
