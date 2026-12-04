const { spawn } = require('node:child_process')
const binding = require('./binding.json')

const child = spawn(binding.command, binding.args, {
  env: { ...process.env, ...binding.env },
  stdio: 'inherit',
  windowsHide: true,
})
child.on('error', (error) => {
  console.error(error.message)
  process.exitCode = 1
})
child.on('exit', (code) => { process.exitCode = code ?? 1 })
