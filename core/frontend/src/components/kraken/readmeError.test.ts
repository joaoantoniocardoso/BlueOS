import axios, { AxiosRequestConfig } from 'axios'
import {
  afterAll, beforeAll, expect, test,
} from 'bun:test'

import frontend from '@/store/frontend'
import { getErrorMessage } from '@/types/common'
import back_axios from '@/utils/api'

import kraken from './KrakenManager'

function adapter(config: AxiosRequestConfig): Promise<never> {
  const isStatus = config.url === frontend.backend_status_url
  const response = {
    data: isStatus ? '' : '{"detail":"Unable to fetch manifest, backend is offline"}',
    status: isStatus ? 204 : 502,
    statusText: '',
    headers: {},
    config,
  }
  if (isStatus) {
    return Promise.resolve(response as never)
  }
  return Promise.reject(new axios.AxiosError('Request failed with status code 502', 'ERR_BAD_RESPONSE', config as never, null, response as never))
}
const defaultAdapter = axios.defaults.adapter
beforeAll(() => {
  axios.defaults.adapter = adapter
  back_axios.defaults.adapter = adapter
})
afterAll(() => {
  axios.defaults.adapter = defaultAdapter
  back_axios.defaults.adapter = defaultAdapter
})

test('a failed readme request carries the backend detail as the error message', async () => {
  const error = await kraken.fetchExtensionReadme('a', '1').then(() => undefined, (rejected) => rejected)

  expect(getErrorMessage(error)).toBe('Unable to fetch manifest, backend is offline')
})
