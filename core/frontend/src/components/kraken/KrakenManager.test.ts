import axios, { AxiosError, AxiosRequestConfig, AxiosResponse } from 'axios'
import {
  afterEach, expect, spyOn, test,
} from 'bun:test'

import frontend from '@/store/frontend'
import back_axios from '@/utils/api'

import kraken, { fetchManifestDownloadedBytes } from './KrakenManager'

type Reply = 'timeout' | AxiosError | unknown

const warn = spyOn(console, 'warn').mockImplementation(() => undefined)

afterEach(() => warn.mockClear())

// Answers each request of a path with the next reply of its list, and records the paths.
async function withBackend(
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
  await withBackend(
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
  await withBackend(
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
  await withBackend(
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
  await withBackend(
    { '/consolidated': ['timeout', []], '/downloads': [[]] },
    async (_requests, signals) => {
      await kraken.fetchConsolidatedManifests({ signal: controller.signal })
      expect(signals['/consolidated']).toBe(controller.signal)
      expect(signals['/downloads']).toBe(controller.signal)
    },
  )
})
