// Exercise the packaged adapters without loading a real workspace or opening a GUI.
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { copyFileSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const source = fileURLToPath(new URL('../engine/adapters/', import.meta.url))
const dir = mkdtempSync(join(tmpdir(), 'aiws adapters '))
try {
  // select-clients uses JXA globals (ObjC, $). Parse only, even on macOS.
  for (const file of ['claude-mcp.cjs', 'dsh.mjs', 'select-clients.js']) {
    execFileSync(process.execPath, ['--check', join(source, file)], { stdio: 'inherit' })
    if (file !== 'select-clients.js') copyFileSync(join(source, file), join(dir, file))
  }

  const probe = join(dir, 'probe.cjs')
  writeFileSync(probe, `
    const args = process.argv.slice(2)
    const params = args.length ? JSON.parse(require('node:fs').readFileSync(0, 'utf8')) : null
    console.log(JSON.stringify({ args, params, binding: process.env.AIWS_PROBE }))
  `)
  const workspace = join(dir, 'test workspace')
  const tool = { name: 'lookup', inputSchema: { type: 'object' } }
  const binding = { command: process.execPath, args: [probe], env: { AIWS_PROBE: 'ok' },
    workspace, tools: [tool] }
  writeFileSync(join(dir, 'binding.json'), JSON.stringify(binding))

  const output = execFileSync(process.execPath, [join(dir, 'claude-mcp.cjs')], { timeout: 10000 })
  assert.deepEqual(JSON.parse(output), { args: [], params: null, binding: 'ok' })

  const dsh = await import(pathToFileURL(join(dir, 'dsh.mjs')))
  const tools = []
  dsh.apply({ tools: { register: item => tools.push(item) } })
  assert.deepEqual(tools.map(item => item.name), ['aiws_lookup'])
  assert.deepEqual(tools[0].parameters, tool.inputSchema)
  const params = { query: '空 格 " $HOME' }
  const result = await tools[0].execute(params, { signal: AbortSignal.timeout(10000) })
  const response = JSON.parse(result)
  assert.deepEqual(response.args, ['--workspace', workspace, 'call', 'lookup', '--params', '-'])
  assert.deepEqual(response.params, params)
  console.log('adapter checks: ok')
} finally {
  rmSync(dir, { recursive: true, force: true })
}
