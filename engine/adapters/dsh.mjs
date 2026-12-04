import { execFile } from 'node:child_process'
import { readFileSync } from 'node:fs'
import { promisify } from 'node:util'

const run = promisify(execFile)
const settings = JSON.parse(readFileSync(new URL('./binding.json', import.meta.url), 'utf8'))
export const name = 'aiws'
export const inject = ['tools']
export function apply(ctx) {
  for (const tool of settings.tools) {
    ctx.tools.register({
      name: 'aiws_' + tool.name,
      description: tool.description || tool.name,
      parameters: tool.inputSchema,
      output: {
        schema: { type: 'string' },
        render: (_args, value) => [{ type: 'text', text: value }],
      },
      async execute(args, execution) {
        const child = run(settings.command,
          [...(settings.args || []), '--workspace', settings.workspace, 'call', tool.name, '--params', '-'],
          { signal: execution.signal, maxBuffer: 8 * 1024 * 1024, windowsHide: true })
        // execFile reports process failures on its promise, including an
        // early exit that closes stdin before a complete write.
        child.child.stdin.on('error', () => {})
        child.child.stdin.end(JSON.stringify(args))
        const { stdout } = await child
        return stdout.trim()
      },
    })
  }
}
