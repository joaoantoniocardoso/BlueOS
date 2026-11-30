import { getErrorMessage } from '@/types/common'

export type FinalizeResult =
  | { phase: 'success', statusText: string }
  | { phase: 'error', message: string }

export default function resolveFinalizeResult(thrownError?: unknown, trackerError?: string | null): FinalizeResult {
  if (thrownError !== undefined) {
    return { phase: 'error', message: `Upload finished, but the extension could not be installed: ${getErrorMessage(thrownError)}` }
  }
  if (trackerError) {
    return { phase: 'error', message: trackerError }
  }
  return { phase: 'success', statusText: 'Extension installed successfully' }
}
