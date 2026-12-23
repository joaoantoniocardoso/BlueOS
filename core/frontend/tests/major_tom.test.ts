import axios from 'axios'
import {
  expect, mock, spyOn, test,
} from 'bun:test'

interface Installed {
  identifier: string
  tag: string
  enabled: boolean
}

interface ActionCase {
  name: string
  internet: boolean
  extensions: Installed[]
  expected: string
}

let installed: Installed[] = []

// The real module starts zenoh, which bun cannot load
mock.module('@/components/kraken/KrakenManager', () => ({ fetchInstalledExtensions: async () => installed }))

const { MAJOR_TOM_IDENTIFIER, resolveMajorTomAction } = await import('../src/utils/major_tom')

function major_tom(tag: string, enabled: boolean): Installed[] {
  return [{ identifier: MAJOR_TOM_IDENTIFIER, tag, enabled }]
}

const CASES: ActionCase[] = [
  {
    name: 'no internet', internet: false, extensions: major_tom('1.0.0', true), expected: 'skip',
  },
  {
    name: 'not installed', internet: true, extensions: [], expected: 'install',
  },
  {
    name: 'disabled with an old tag', internet: true, extensions: major_tom('1.0.0', false), expected: 'skip',
  },
  {
    name: 'enabled with an old tag', internet: true, extensions: major_tom('1.0.0', true), expected: 'update',
  },
  {
    name: 'enabled with an old tag after a disabled one',
    internet: true,
    extensions: [...major_tom('0.9.0', false), ...major_tom('1.0.0', true)],
    expected: 'update',
  },
  {
    name: 'same tag', internet: true, extensions: major_tom('2.0.0', true), expected: 'skip',
  },
]

test.each(CASES)('$name', async ({ internet, extensions, expected }: ActionCase) => {
  installed = extensions
  const get = spyOn(axios, 'get').mockResolvedValue({ data: { tag: '2.0.0' } })
  expect(await resolveMajorTomAction(internet)).toBe(expected)
  get.mockRestore()
})
