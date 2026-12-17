import { spawnSync } from 'node:child_process'
import { readdirSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const scriptsDir = path.dirname(fileURLToPath(import.meta.url))
const webDir = path.resolve(scriptsDir, '..')

const testFiles = readdirSync(scriptsDir)
  .filter((name) => name.startsWith('test-') && name.endsWith('.mjs'))
  .sort()

let passed = 0
let failed = 0
const failedFiles = []

for (const file of testFiles) {
  const relPath = path.join('scripts', file)
  console.log(`\n=== Running ${relPath} ===`)
  const result = spawnSync(
    process.execPath,
    ['--experimental-strip-types', relPath],
    { cwd: webDir, stdio: 'inherit' },
  )
  if (result.status === 0) {
    passed += 1
  } else {
    failed += 1
    failedFiles.push(relPath)
  }
}

console.log(`\nSummary: ${passed}/${testFiles.length} script suites passed, ${failed} failed.`)
if (failedFiles.length > 0) {
  console.error(`Failed suites: ${failedFiles.join(', ')}`)
  process.exit(1)
}
