import axios, { AxiosRequestConfig, AxiosResponse } from 'axios'
import { expect, test } from 'bun:test'

import frontend from '@/store/frontend'
import back_axios from '@/utils/api'

import kraken from './KrakenManager'

async function withBackend(
  respond: (config: AxiosRequestConfig) => unknown,
  run: (requests: AxiosRequestConfig[]) => Promise<void>,
): Promise<void> {
  const requests: AxiosRequestConfig[] = []
  function adapter(config: AxiosRequestConfig): Promise<never> {
    requests.push(config)
    return Promise.resolve({
      data: respond(config), status: 200, statusText: 'OK', headers: {}, config,
    } as never)
  }
  const defaultAdapter = axios.defaults.adapter
  const backDefaultAdapter = back_axios.defaults.adapter
  // back_axios copied the adapter when it was created, so it needs its own override.
  axios.defaults.adapter = adapter
  back_axios.defaults.adapter = adapter
  frontend.setBackendStatusRequest(Promise.resolve({ status: 204 } as AxiosResponse))
  try {
    await run(requests)
  } finally {
    axios.defaults.adapter = defaultAdapter
    back_axios.defaults.adapter = backDefaultAdapter
    // The "recently online" cache of back_axios would skip the /status check of the next test file.
    frontend.setBackendOffline(true)
  }
}

const JOBS = [
  { id: '__default_install_a', status: 'pending', error: null },
  { id: '__default_install_b', status: 'failed', error: 'pull access denied for b' },
  { id: '1234-5678', status: 'failed', error: 'an install the user started' },
]

test('only failed jobs that kraken started to install a default extension are returned', async () => {
  await withBackend(() => JOBS, async (requests) => {
    const failed = await kraken.fetchFailedDefaultInstallJobs()

    expect(requests.map((request) => request.url)).toEqual(['/kraken/v2.0/jobs/'])
    expect(failed).toEqual([JOBS[1]] as never)
  })
})

test('a job is deleted by its id', async () => {
  await withBackend(() => undefined, async (requests) => {
    await kraken.deleteJob('__default_install_b')

    expect(requests.map((request) => [request.method, request.url])).toEqual([
      ['delete', '/kraken/v2.0/jobs/__default_install_b'],
    ])
  })
})
