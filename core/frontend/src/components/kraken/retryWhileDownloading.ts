import { AxiosError } from 'axios'

const POLL_INTERVAL_MS = 2000

export type RetryOptions = { onProgress?: (bytes: number) => void, signal?: AbortSignal }

/**
 * Calls request. When it times out while the backend still downloads, it does not call again right away, because
 * each call waits in the backend and builds its own answer when the download ends. It reads the byte count every 2 s
 * instead, and calls once more when the backend lists no download, that is when the download ended. A backend ends a
 * stalled download by itself, so this wait is bounded there.
 * @param request The call to repeat. It must be safe to send again, and it must fail with an axios timeout error
 * for the wait to start
 * @param readBytes Reads the bytes the backend downloaded so far, or undefined when it lists no download
 * @param options.onProgress Called with each byte count that is read
 * @param options.signal The signal that cancels request and readBytes
 * @returns The result of the first call that does not time out, or of the call sent again
 * @throws The timeout error, when the call that was sent again times out too or the byte count cannot be read
 */
export default async function retryWhileDownloading<T>(
  request: () => Promise<T>,
  readBytes: () => Promise<number | undefined>,
  options: RetryOptions = {},
): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined
  let polling = false

  // While a call waits, the page shows the byte count. A failed read only ends the poll. A read that ends after its
  // call ended is dropped, so it cannot report or log by itself.
  async function poll(): Promise<void> {
    let bytes: number | undefined
    try {
      bytes = await readBytes()
    } catch (error) {
      if (polling && !options.signal?.aborted) {
        console.warn(`Catalog download size not available: ${error}`)
      }
      return
    }
    if (!polling) {
      return
    }
    if (bytes !== undefined) {
      options.onProgress?.(bytes)
    }
    timer = setTimeout(poll, POLL_INTERVAL_MS)
  }

  async function callWithPoll(): Promise<T> {
    polling = true
    timer = setTimeout(poll, POLL_INTERVAL_MS)
    try {
      return await request()
    } finally {
      polling = false
      clearTimeout(timer)
    }
  }

  try {
    return await callWithPoll()
  } catch (error) {
    if (!(error instanceof AxiosError) || error.code !== AxiosError.ECONNABORTED) {
      throw error
    }
    for (;;) {
      let bytes: number | undefined
      try {
        bytes = await readBytes()
      } catch (readError) {
        if (!options.signal?.aborted) {
          console.warn(`Catalog download size not available: ${readError}`)
        }
        throw error
      }
      if (options.signal?.aborted) {
        throw error
      }
      if (bytes === undefined) {
        return callWithPoll()
      }
      options.onProgress?.(bytes)
      await new Promise((resolve) => { setTimeout(resolve, POLL_INTERVAL_MS) })
    }
  }
}
