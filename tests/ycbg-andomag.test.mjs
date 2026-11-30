import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { classifyLot } from '../lib/regulatory/baoanMatch.js'

const read = path => JSON.parse(readFileSync(new URL(path, import.meta.url), 'utf8'))
const products = read('../api-lib/baoan_products.json')
const { lot, cases } = read('./fixtures/ycbg-andomag.json')
for (const { fields, level } of cases) {
  test('Andomag B6 ' + JSON.stringify(fields), () => {
    const result = classifyLot({ ...lot, ...fields }, products)
    assert.equal(result.level, level)
    if (level === 'exact') assert.ok(result.hits.some(hit => hit.brand === 'Andomag B6'))
  })
}
