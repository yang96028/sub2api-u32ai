import { createPinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { checkUpdates, getDeploymentStatus, getRollbackVersions, performUpdate, restartService, rollback, type VersionInfo } from '@/api/admin/system'
import { useAppStore } from '@/stores/app'
import VersionBadge from '@/components/common/VersionBadge.vue'

vi.mock('@/stores', async () => ({
  useAuthStore: () => ({ isAdmin: true }),
  useAppStore: (await import('@/stores/app')).useAppStore
}))
vi.mock('@/api/admin/system', () => ({
  checkUpdates: vi.fn(),
  getRollbackVersions: vi.fn(),
  getDeploymentStatus: vi.fn(),
  performUpdate: vi.fn(),
  restartService: vi.fn(),
  rollback: vi.fn()
}))
vi.mock('vue-i18n', async (importOriginal) => ({
  ...await importOriginal<typeof import('vue-i18n')>(),
  useI18n: () => ({ t: (key: string) => key })
}))

const upstream: VersionInfo = {
  current_version: '2.26.0',
  latest_version: '2.26.1',
  has_update: true,
  build_type: 'release',
  cached: false,
  release_info: { name: 'Release', body: '', published_at: '', html_url: 'https://example.test/release' }
}

const privateRelease: VersionInfo = {
  ...upstream,
  current_version: 'v2.26.0-u32ai.1',
  latest_version: 'v2.26.0-u32ai.2',
  private_site: 'u32ai',
  deployment_enabled: false,
  deployment_phase: 'verified',
  database_rollback: 'unknown'
}

async function openBadge(response: VersionInfo) {
  vi.mocked(checkUpdates).mockResolvedValue(response)
  const pinia = createPinia()
  const wrapper = mount(VersionBadge, { global: { plugins: [pinia], stubs: { Icon: true } } })
  await flushPromises()
  await wrapper.get('button').trigger('click')
  return { wrapper, store: useAppStore(pinia) }
}

describe('VersionBadge private releases', () => {
  beforeEach(() => vi.resetAllMocks())

  it.each([
    { build_type: 'release', has_update: true },
    { build_type: 'source', has_update: true },
    { build_type: 'source', has_update: false }
  ])('shows only private release information and refresh for %o', async (build) => {
    const { wrapper, store } = await openBadge({ ...privateRelease, ...build })
    expect(wrapper.text()).toContain('version.privateDeploymentDisabled')
    expect(wrapper.text()).toContain('version.verifiedTarget')
    expect(wrapper.text()).toContain('v2.26.0-u32ai.2')
    expect(wrapper.text()).not.toContain('vv2.26.0')
    expect(wrapper.text()).toContain('verified')
    expect(wrapper.text()).toContain('unknown')
    expect(wrapper.findAll('button')).toHaveLength(2)
    expect(wrapper.find('a').exists()).toBe(false)
    expect(wrapper.find('code').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('version.sourceModeHint')
    expect(await store.fetchVersion()).toMatchObject({
      private_site: 'u32ai', deployment_enabled: false, deployment_phase: 'verified', database_rollback: 'unknown', cached: true
    })
    expect(checkUpdates).toHaveBeenCalledTimes(1)

    vi.mocked(checkUpdates).mockResolvedValue({ ...privateRelease, deployment_phase: 'rejected', has_update: false, database_rollback: undefined })
    await wrapper.get('button[title="version.refresh"]').trigger('click')
    await flushPromises()
    expect(checkUpdates).toHaveBeenLastCalledWith(true)
    expect(wrapper.text()).toContain('rejected')
    expect(wrapper.text()).not.toContain('v2.26.0-u32ai.2')
    expect(wrapper.text()).toContain('version.notReported')
    expect(performUpdate).not.toHaveBeenCalled()
    expect(getRollbackVersions).not.toHaveBeenCalled()
    expect(rollback).not.toHaveBeenCalled()
    expect(restartService).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('sends only the verified target and shows the host job', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const target = 'v2.26.0-u32ai.2'
    vi.mocked(getDeploymentStatus).mockResolvedValue({ job: { to: target, operation: 'upgrade', phase: 'succeeded' } })
    vi.mocked(performUpdate).mockResolvedValue({ message: '', need_restart: false, job: { to: target, operation: 'upgrade', phase: 'queued' } })
    const { wrapper } = await openBadge({ ...privateRelease, deployment_enabled: true, database_rollback: 'same-schema' })
    try {
      const button = wrapper.findAll('button').find(item => item.text() === 'version.privateUpgradeNow')
      expect(button).toBeDefined()
      await button!.trigger('click')
      await flushPromises()
      expect(performUpdate).toHaveBeenCalledWith(target)
      expect(wrapper.get('[role="status"]').text()).toContain('succeeded')
      expect(wrapper.find('a').exists()).toBe(false)
    } finally {
      wrapper.unmount()
      confirm.mockRestore()
    }
  })

  it('rolls back only to the version offered by the host', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const target = 'v2.26.0-u32ai.1'
    const current = 'v2.26.0-u32ai.2'
    const result = { to: target, operation: 'rollback', phase: 'rollback_succeeded' } as const
    vi.mocked(getDeploymentStatus)
      .mockResolvedValueOnce({ job: { to: current, operation: 'upgrade', phase: 'succeeded' }, rollback_target: target })
      .mockResolvedValue({ job: result })
    vi.mocked(rollback).mockResolvedValue({ message: '', need_restart: false, job: { ...result, phase: 'queued' } })
    const { wrapper } = await openBadge({ ...privateRelease, current_version: current, has_update: false, deployment_enabled: true })
    try {
      await flushPromises()
      const button = wrapper.findAll('button').find(item => item.text() === 'version.privateRollbackNow')
      expect(button).toBeDefined()
      await button!.trigger('click')
      await flushPromises()
      expect(rollback).toHaveBeenCalledTimes(1)
      expect(rollback).toHaveBeenCalledWith(target)
      expect(getRollbackVersions).not.toHaveBeenCalled()
      expect(wrapper.get('[role="status"]').text()).toContain('rollback_succeeded')
      expect(wrapper.text()).not.toContain('version.privateRollbackNow')
    } finally {
      wrapper.unmount()
      confirm.mockRestore()
    }
  })

  it('keeps upstream controls after a refresh without private-site metadata', async () => {
    const { wrapper, store } = await openBadge(privateRelease)
    vi.mocked(checkUpdates).mockResolvedValue(upstream)
    await wrapper.get('button[title="version.refresh"]').trigger('click')
    await flushPromises()
    expect(store.privateSite).toBeUndefined()
    expect(store.deploymentEnabled).toBeUndefined()
    expect(wrapper.text()).toContain('version.updateNow')
    expect(wrapper.get('a').attributes('href')).toBe(upstream.release_info?.html_url)
    wrapper.unmount()
  })
})
