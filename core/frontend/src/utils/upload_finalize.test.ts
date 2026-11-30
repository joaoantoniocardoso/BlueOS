import { expect, test } from 'bun:test'

import resolveFinalizeResult from './upload_finalize'

test('a clean finalize is a success', () => {
  expect(resolveFinalizeResult()).toEqual({ phase: 'success', statusText: 'Extension installed successfully' })
})

test('a thrown error is a failure', () => {
  expect(resolveFinalizeResult(new Error('boom'))).toEqual({
    phase: 'error',
    message: 'Upload finished, but the extension could not be installed: boom',
  })
})

test('a failed response shows the detail of the backend, not the Axios class name', () => {
  const error = Object.assign(new Error('Request failed with status code 500'), {
    name: 'AxiosError',
    response: { data: { detail: 'No such image' } },
  })
  expect(resolveFinalizeResult(error)).toEqual({
    phase: 'error',
    message: 'Upload finished, but the extension could not be installed: No such image',
  })
})

test('a pull error reported by the tracker is a failure even when the request resolved', () => {
  expect(resolveFinalizeResult(undefined, 'Error: pull failed')).toEqual({ phase: 'error', message: 'Error: pull failed' })
})
