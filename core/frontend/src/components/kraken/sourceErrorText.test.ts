import { expect, test } from 'bun:test'

import sourceErrorText from './sourceErrorText'

test('keeps the error text when the error has no response', () => {
  expect(sourceErrorText('Unable to add manifest source', new Error('Network Error')))
    .toBe('Unable to add manifest source: Error: Network Error')
})
