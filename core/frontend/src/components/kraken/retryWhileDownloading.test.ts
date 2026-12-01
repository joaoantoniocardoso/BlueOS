import { AxiosError, CanceledError } from 'axios'
import {
  afterEach, expect, jest, mock, spyOn, test,
} from 'bun:test'

import retryWhileDownloading from './retryWhileDownloading'

const warn = spyOn(console, 'warn').mockImplementation(() => undefined)

afterEach(() => {
  jest.useRealTimers()
  warn.mockClear()
})

function timeout(): AxiosError {
  return new AxiosError('timeout of 25000ms exceeded', AxiosError.ECONNABORTED)
}

// Each call of the returned request fails with a timeout, until its list of outcomes ends with a value.
function requestOf(...outcomes: Array<'timeout' | string>): ReturnType<typeof mock> {
  let call = 0
  return mock(() => {
    const outcome = outcomes[call]
    call += 1
    return outcome === 'timeout' ? Promise.reject(timeout()) : Promise.resolve(outcome)
  })
}

// Each call answers with the next count, and repeats the last one when the list ends. undefined means that
// kraken lists no download.
function bytesOf(...counts: Array<number | undefined>): ReturnType<typeof mock> {
  let call = 0
  return mock(() => {
    call += 1
    return Promise.resolve(counts[Math.min(call, counts.length) - 1])
  })
}

function deferred<T>(): { promise: Promise<T>, resolve: (value: T) => void, reject: (error: unknown) => void } {
  let resolve!: (value: T) => void
  let reject!: (error: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

// Moves the fake clock and lets the promises that wait for it run.
async function advance(ms: number): Promise<void> {
  jest.advanceTimersByTime(ms)
  for (let i = 0; i < 10; i += 1) {
    await Promise.resolve()
  }
}

// Calls of the request that the test settles by hand, in the order they were sent.
function manualRequest(): { request: ReturnType<typeof mock>, calls: Array<ReturnType<typeof deferred<string>>> } {
  const calls: Array<ReturnType<typeof deferred<string>>> = []
  const request = mock(() => {
    calls.push(deferred<string>())
    return calls[calls.length - 1].promise
  })
  return { request, calls }
}

test('a timeout while kraken downloads does not send the call again until no download is listed', async () => {
  jest.useFakeTimers()
  const { request, calls } = manualRequest()
  const readBytes = bytesOf(3000, 1000, 2000, undefined)
  const onProgress = mock((_bytes: number) => undefined)

  const result = retryWhileDownloading(request, readBytes, { onProgress })
  await advance(2000)
  calls[0].reject(timeout())
  await advance(0)
  await advance(2000)
  expect(request).toHaveBeenCalledTimes(1)
  await advance(2000)
  expect(request).toHaveBeenCalledTimes(2)
  calls[1].resolve('catalog')

  expect(await result).toBe('catalog')
  expect(onProgress.mock.calls).toEqual([[3000], [1000], [2000]])
})

test('a download listed with 0 bytes is still running', async () => {
  jest.useFakeTimers()
  const { request, calls } = manualRequest()
  const readBytes = bytesOf(0, undefined)

  const result = retryWhileDownloading(request, readBytes)
  calls[0].reject(timeout())
  await advance(0)
  expect(request).toHaveBeenCalledTimes(1)
  await advance(2000)
  expect(request).toHaveBeenCalledTimes(2)
  calls[1].resolve('catalog')

  expect(await result).toBe('catalog')
})

test('a call that is sent again and times out too is not sent a third time', async () => {
  jest.useFakeTimers()
  const { request, calls } = manualRequest()
  const readBytes = bytesOf(undefined)

  const result = retryWhileDownloading(request, readBytes).catch((error) => error)
  calls[0].reject(timeout())
  await advance(0)
  expect(request).toHaveBeenCalledTimes(2)
  await advance(25000)
  calls[1].reject(timeout())
  await advance(0)

  expect(request).toHaveBeenCalledTimes(2)
  expect((await result).message).toContain('timeout of 25000ms exceeded')
  expect(request).toHaveBeenCalledTimes(2)
})

test('an abort while the call waits for the download ends the wait with no new call and no warning', async () => {
  jest.useFakeTimers()
  const controller = new AbortController()
  const { request, calls } = manualRequest()
  const readBytes = bytesOf(1000)

  const result = retryWhileDownloading(request, readBytes, { signal: controller.signal }).catch((error) => error)
  calls[0].reject(timeout())
  await advance(0)
  controller.abort()
  await advance(2000)

  expect((await result).message).toContain('timeout of 25000ms exceeded')
  expect(request).toHaveBeenCalledTimes(1)
  expect(warn).toHaveBeenCalledTimes(0)
})

test.each([
  ['an old kraken answers 405', new AxiosError('Request failed with status code 405', AxiosError.ERR_BAD_REQUEST)],
  ['kraken answers 500', new AxiosError('Request failed with status code 500', AxiosError.ERR_BAD_RESPONSE)],
  ['the network fails', new AxiosError('Network Error', AxiosError.ERR_NETWORK)],
])('when %s to the check after a timeout, the timeout error is thrown and the reason is logged', async (
  _name,
  failure,
) => {
  const request = requestOf('timeout', 'catalog')
  const readBytes = mock(() => Promise.reject(failure))

  await expect(retryWhileDownloading(request, readBytes)).rejects.toThrow('timeout of 25000ms exceeded')
  expect(request).toHaveBeenCalledTimes(1)
  expect(readBytes).toHaveBeenCalledTimes(1)
  expect(warn).toHaveBeenCalledTimes(1)
  expect(String(warn.mock.calls[0])).toContain(failure.message)
})

test('an error that is not a timeout is thrown at once', async () => {
  const request = mock(() => Promise.reject(new Error('Request failed with status code 502')))
  const readBytes = bytesOf(1000)

  await expect(retryWhileDownloading(request, readBytes)).rejects.toThrow('502')
  expect(readBytes).toHaveBeenCalledTimes(0)
})

test('the poll reports the byte count every 2 s while the request waits', async () => {
  jest.useFakeTimers()
  const pending = deferred<string>()
  const request = mock(() => pending.promise)
  const readBytes = bytesOf(1000, 2000)
  const onProgress = mock((_bytes: number) => undefined)

  const result = retryWhileDownloading(request, readBytes, { onProgress })
  await advance(1999)
  expect(onProgress).toHaveBeenCalledTimes(0)
  await advance(1)
  expect(onProgress.mock.calls).toEqual([[1000]])
  await advance(2000)
  expect(onProgress.mock.calls).toEqual([[1000], [2000]])

  pending.resolve('catalog')
  expect(await result).toBe('catalog')
  expect(request).toHaveBeenCalledTimes(1)
})

type Pending = { resolve: (value: string) => void, reject: (error: unknown) => void }

test.each([
  ['succeeds', (pending: Pending) => pending.resolve('catalog')],
  ['fails', (pending: Pending) => pending.reject(new Error('Request failed with status code 502'))],
  ['is aborted', (_pending: Pending, controller: AbortController) => controller.abort()],
])('the poll stops when the request %s', async (_name, finish) => {
  jest.useFakeTimers()
  const controller = new AbortController()
  const pending = deferred<string>()
  controller.signal.addEventListener('abort', () => pending.reject(new CanceledError()))
  const readBytes = bytesOf(1000)

  const settled = retryWhileDownloading(() => pending.promise, readBytes, { signal: controller.signal })
    .catch(() => undefined)
  await advance(2000)
  finish(pending, controller)
  await settled
  await advance(20000)

  expect(readBytes).toHaveBeenCalledTimes(1)
  expect(warn).toHaveBeenCalledTimes(0)
})

test.each([
  ['succeeds', (read: { resolve: (bytes: number) => void }) => read.resolve(5000)],
  ['fails', (read: { reject: (error: unknown) => void }) => read.reject(new Error('Network Error'))],
])('a poll read that %s after the request ended does not report or log', async (_name, finish) => {
  jest.useFakeTimers()
  const pending = deferred<string>()
  const read = deferred<number>()
  const readBytes = mock(() => read.promise)
  const onProgress = mock((_bytes: number) => undefined)

  const result = retryWhileDownloading(() => pending.promise, readBytes, { onProgress })
  await advance(2000)
  pending.resolve('catalog')
  await result
  finish(read)
  await advance(20000)

  expect(onProgress).toHaveBeenCalledTimes(0)
  expect(readBytes).toHaveBeenCalledTimes(1)
  expect(warn).toHaveBeenCalledTimes(0)
})

test('an abort during the check after a timeout ends the wait with the timeout error and no warning', async () => {
  const controller = new AbortController()
  const request = requestOf('timeout', 'catalog')
  const readBytes = mock(() => {
    controller.abort()
    return Promise.reject(new CanceledError())
  })

  await expect(retryWhileDownloading(request, readBytes, { signal: controller.signal })).rejects.toThrow('timeout of')
  expect(request).toHaveBeenCalledTimes(1)
  expect(warn).toHaveBeenCalledTimes(0)
})

test('a failed poll stops the poll, logs the reason and does not change the result', async () => {
  jest.useFakeTimers()
  const pending = deferred<string>()
  const readBytes = mock(() => Promise.reject(new AxiosError('Request failed with status code 405')))
  const onProgress = mock((_bytes: number) => undefined)

  const result = retryWhileDownloading(() => pending.promise, readBytes, { onProgress })
  await advance(2000)
  await advance(20000)
  pending.resolve('catalog')

  expect(await result).toBe('catalog')
  expect(readBytes).toHaveBeenCalledTimes(1)
  expect(warn).toHaveBeenCalledTimes(1)
  expect(String(warn.mock.calls[0])).toContain('405')
  expect(onProgress).toHaveBeenCalledTimes(0)
})

test('after a failed poll, a timeout ends the wait with the timeout error as before', async () => {
  jest.useFakeTimers()
  const pending = deferred<string>()
  const readBytes = mock(() => Promise.reject(new AxiosError('Request failed with status code 405')))

  const result = retryWhileDownloading(() => pending.promise, readBytes)
  await advance(2000)
  pending.reject(timeout())

  await expect(result).rejects.toThrow('timeout of 25000ms exceeded')
  expect(readBytes).toHaveBeenCalledTimes(2)
})
