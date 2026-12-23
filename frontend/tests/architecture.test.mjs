import test from 'node:test'
import assert from 'node:assert/strict'
import { readdirSync } from 'node:fs'
import { relative, resolve } from 'node:path'
import ts from 'typescript'

test('all workspace TS modules are reachable from main.tsx', () => {
  const root = resolve('src')
  const program = ts.createProgram([resolve(root, 'main.tsx')], {
    jsx: ts.JsxEmit.ReactJSX,
    module: ts.ModuleKind.ESNext,
    moduleResolution: ts.ModuleResolutionKind.Bundler,
    types: [],
    noLib: true,
  })
  const used = new Set(program.getSourceFiles().map((file) => relative(root, file.fileName)))
  const unused = readdirSync(root, { recursive: true }).filter(
    (path) => /(?<!\.d)\.tsx?$/.test(path) && !used.has(path),
  )
  assert.deepEqual(unused, [])
})
