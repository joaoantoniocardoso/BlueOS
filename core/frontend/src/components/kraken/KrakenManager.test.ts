import axios, { AxiosError, AxiosRequestConfig, AxiosResponse } from 'axios'
import {
  afterEach, beforeEach, expect, jest, spyOn, test,
// eslint-disable-next-line import/no-unresolved
} from 'bun:test'

import frontend from '@/store/frontend'
import type { InstalledExtensionData } from '@/types/kraken'
import back_axios from '@/utils/api'

import kraken, { fetchManifestDownloadedBytes, finalizeExtension, updateExtensionToVersion } from './KrakenManager'

type Reply = 'timeout' | AxiosError | unknown

const warn = spyOn(console, 'warn').mockImplementation(() => undefined)

function noop(): void {
  // intentionally empty
}

interface Captured {
  signal: AbortSignal
  timeout?: number
  onDownloadProgress: (event: object) => void
  resolve: () => void
  reject: (error: Error) => void
}
let captured: Captured | undefined

function adapter(config: AxiosRequestConfig): Promise<unknown> {
  const response = {
    data: '', status: 200, statusText: 'OK', headers: {}, config,
  }
  if (config.url === '/status') {
    return Promise.resolve({ ...response, status: 204 })
  }
  return new Promise((resolve, reject) => {
    captured = config as unknown as Captured
    config.signal?.addEventListener('abort', () => reject(new Error('canceled')))
    captured.resolve = () => resolve(response)
    captured.reject = reject
  })
}
const defaultAdapter = axios.defaults.adapter
const backDefaultAdapter = back_axios.defaults.adapter

beforeEach(() => {
  // back_axios copied the adapter when it was created, so it needs its own override.
  axios.defaults.adapter = adapter as never
  back_axios.defaults.adapter = adapter as never
})

afterEach(() => {
  axios.defaults.adapter = defaultAdapter
  back_axios.defaults.adapter = backDefaultAdapter
  // back_axios skips the /status check for 3 s after an online result, which would leak into other test files.
  frontend.setBackendOffline(true)
  jest.useRealTimers()
  captured = undefined
  warn.mockClear()
})

async function started(call: () => Promise<void>): Promise<{ result: Promise<unknown>, config: Captured }> {
  const result = call().then(() => 'ok', (error) => error)
  // the request is issued after a few promise ticks, so wait for it instead of counting them
  for (let tick = 0; tick < 100 && !captured; tick += 1) {
    await Promise.resolve()
  }
  if (!captured) {
    throw new Error('the request was never issued')
  }
  return { result, config: captured }
}

test('aborts only after 120 s without progress, with a readable message', async () => {
  jest.useFakeTimers()
  const { result, config } = await started(() => updateExtensionToVersion('a.b', '1', noop))
  for (let i = 0; i < 5; i += 1) {
    jest.advanceTimersByTime(100000)
    config.onDownloadProgress({})
  }
  expect(config.signal.aborted).toBe(false)
  jest.advanceTimersByTime(119999)
  expect(config.signal.aborted).toBe(false)
  jest.advanceTimersByTime(1)
  expect(config.signal.aborted).toBe(true)
  expect((await result as Error).message).toBe('No data from the vehicle for 120 s, aborted')
})

test('clears the timer on success', async () => {
  jest.useFakeTimers()
  const { result, config } = await started(() => updateExtensionToVersion('a.b', '1', noop))
  config.resolve()
  expect(await result).toBe('ok')
  expect(jest.getTimerCount()).toBe(0)
})

test('finalizeExtension is covered by the watchdog and has no wall-clock timeout', async () => {
  jest.useFakeTimers()
  const extension = {
    identifier: 'a.b', name: 'n', docker: 'd', tag: 't',
  } as InstalledExtensionData
  const { result, config } = await started(() => finalizeExtension(extension, 'tmp', noop))
  // axios fills in its default of 0, which means no timeout
  expect(config.timeout).toBeFalsy()
  jest.advanceTimersByTime(120000)
  expect((await result as Error).message).toContain('No data from the vehicle')
})

test('a real request error is not reported as an idle timeout', async () => {
  jest.useFakeTimers()
  const { result, config } = await started(() => updateExtensionToVersion('a.b', '1', noop))
  config.reject(new Error('Request failed with status code 500'))
  expect((await result as Error).message).toBe('Request failed with status code 500')
  expect(jest.getTimerCount()).toBe(0)
})

interface Call { method?: string, url: string, data?: any }

async function withBackend(run: (calls: Call[]) => Promise<void>): Promise<void> {
  const calls: Call[] = []
  function recordingAdapter(config: AxiosRequestConfig): Promise<never> {
    const data = typeof config.data === 'string' ? JSON.parse(config.data) : config.data
    calls.push({ method: config.method, url: config.url ?? '', data })
    return Promise.resolve({
      data: [], status: 200, statusText: 'OK', headers: {}, config,
    } as never)
  }
  const defaultAdapter = axios.defaults.adapter
  const backDefaultAdapter = back_axios.defaults.adapter
  // back_axios copied the adapter when it was created, so it needs its own override.
  axios.defaults.adapter = recordingAdapter
  back_axios.defaults.adapter = recordingAdapter
  try {
    frontend.setBackendStatusRequest(Promise.resolve({ status: 204 } as AxiosResponse))
    await run(calls)
  } finally {
    axios.defaults.adapter = defaultAdapter
    back_axios.defaults.adapter = backDefaultAdapter
    // back_axios remembers an online answer for 3 s, and that would make the next test file skip its /status check
    frontend.setBackendOffline(true)
  }
}

test('extension URLs encode the identifier and the tag', async () => {
  const id = 'a/b?c#d'
  const tag = '1.0/../x'
  await withBackend(async (calls) => {
    await kraken.enableExtension(id, tag)
    await kraken.disableExtension(id)
    await kraken.uninstallExtension(id)
    await kraken.restartExtension(id)
    await kraken.updateExtensionToVersion(id, tag, () => undefined)
    const enc = 'a%2Fb%3Fc%23d'
    expect(calls.map((call) => call.url)).toEqual([
      `/kraken/v2.0/extension/${enc}/1.0%2F..%2Fx/enable`,
      `/kraken/v2.0/extension/${enc}/disable`,
      `/kraken/v2.0/extension/${enc}`,
      `/kraken/v2.0/extension/${enc}/restart`,
      `/kraken/v2.0/extension/${enc}/1.0%2F..%2Fx`,
    ])
  })
})

test('install and finalize send an object for null permissions', async () => {
  const extension = {
    identifier: 'ab.cd', name: 'n', docker: 'd', tag: 't', permissions: null, user_permissions: null,
  } as any
  await withBackend(async (calls) => {
    await kraken.installExtension(extension, 'always', () => undefined)
    await kraken.finalizeExtension(extension, 'temp', () => undefined)
    expect(calls).toHaveLength(2)
    expect(calls[0].data.pull).toBe('always')
    for (const call of calls) {
      expect(call.data.permissions).toBe('{}')
      expect(call.data.user_permissions).toBe('')
    }
  })
})

test('install and finalize reject invalid permissions and send nothing', async () => {
  const extension: any = {
    identifier: 'ab.cd', name: 'n', docker: 'd', tag: 't', permissions: '{bad', user_permissions: null,
  }
  await withBackend(async (calls) => {
    await expect(kraken.installExtension(extension, 'always', () => undefined)).rejects.toThrow('Invalid permissions')
    await expect(kraken.finalizeExtension(extension, 'temp', () => undefined)).rejects.toThrow('Invalid permissions')
    expect(calls).toEqual([])
  })
})

// Answers each request of a path with the next reply of its list, and records the paths.
async function withReplies(
  replies: Record<string, Reply[]>,
  run: (requests: string[], signals: Record<string, unknown>) => Promise<void>,
): Promise<void> {
  const requests: string[] = []
  const signals: Record<string, unknown> = {}
  function adapter(config: AxiosRequestConfig): Promise<never> {
    const path = (config.url ?? '').replace('/kraken/v2.0/manifest', '')
    requests.push(path)
    signals[path] = config.signal
    const reply = replies[path]?.shift()
    if (reply === 'timeout') {
      return Promise.reject(new AxiosError('timeout of 25000ms exceeded', AxiosError.ECONNABORTED, config as never))
    }
    if (reply instanceof AxiosError) {
      return Promise.reject(reply)
    }
    return Promise.resolve({
      data: reply, status: 200, statusText: 'OK', headers: {}, config,
    } as never)
  }
  const defaultAdapter = axios.defaults.adapter
  const backDefaultAdapter = back_axios.defaults.adapter
  // back_axios copied the adapter when it was created, so it needs its own override.
  axios.defaults.adapter = adapter
  back_axios.defaults.adapter = adapter
  try {
    frontend.setBackendStatusRequest(Promise.resolve({ status: 204 } as AxiosResponse))
    await run(requests, signals)
  } finally {
    axios.defaults.adapter = defaultAdapter
    back_axios.defaults.adapter = backDefaultAdapter
    // back_axios remembers an online answer for 3 s, and that would make the next test file skip its /status check
    frontend.setBackendOffline(true)
  }
}

test('the catalog call that times out is sent again once the downloads route lists no download', async () => {
  const progress: number[] = []
  await withReplies(
    { '/consolidated': ['timeout', []], '/downloads': [[]] },
    async (requests) => {
      const catalog = await kraken.fetchConsolidatedManifests({ onProgress: (bytes) => progress.push(bytes) })
      expect(catalog).toEqual([])
      expect(requests).toEqual(['/consolidated', '/downloads', '/consolidated'])
      expect(progress).toEqual([])
    },
  )
})

test('the byte count is the sum of all listed downloads, and undefined when none is listed', async () => {
  await withReplies(
    {
      '/downloads': [
        [{ url: 'http://a', received_bytes: 1000 }, { url: 'http://b', received_bytes: 500 }],
        [{ url: 'http://a', received_bytes: 0 }],
        [],
      ],
    },
    async () => {
      expect(await fetchManifestDownloadedBytes()).toBe(1500)
      expect(await fetchManifestDownloadedBytes()).toBe(0)
      expect(await fetchManifestDownloadedBytes()).toBeUndefined()
    },
  )
})

test('an old kraken that answers 405 to the downloads route gives the timeout error', async () => {
  const oldKraken = new AxiosError('Request failed with status code 405', AxiosError.ERR_BAD_REQUEST)
  await withReplies(
    { '/consolidated': ['timeout', []], '/downloads': [oldKraken] },
    async (requests) => {
      await expect(kraken.fetchConsolidatedManifests()).rejects.toThrow('timeout of 25000ms exceeded')
      expect(requests).toEqual(['/consolidated', '/downloads'])
      expect(String(warn.mock.calls[0])).toContain('405')
    },
  )
})

test('the signal of the call reaches the catalog request and the downloads read', async () => {
  const controller = new AbortController()
  await withReplies(
    { '/consolidated': ['timeout', []], '/downloads': [[]] },
    async (_requests, signals) => {
      await kraken.fetchConsolidatedManifests({ signal: controller.signal })
      expect(signals['/consolidated']).toBe(controller.signal)
      expect(signals['/downloads']).toBe(controller.signal)
    },
  )
})
