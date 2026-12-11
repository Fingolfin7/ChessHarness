import test from 'node:test'
import assert from 'node:assert/strict'

import {
  applyEvaluation,
  evaluationForView,
  formatEvaluation,
  whiteBarPercent,
} from '../src/utils/evaluation.js'

test('formats centipawn, mate and finished positions like lichess', () => {
  assert.equal(formatEvaluation({ cp: 48, mate: null }), '+0.5')
  assert.equal(formatEvaluation({ cp: -210, mate: null }), '-2.1')
  assert.equal(formatEvaluation({ cp: 3, mate: null }), '0.0')
  assert.equal(formatEvaluation({ cp: null, mate: 3 }), '#3')
  assert.equal(formatEvaluation({ cp: null, mate: -2 }), '#-2')
  assert.equal(formatEvaluation({ cp: null, mate: 0, win_chance: 0 }), '0-1')
})

test('bar keeps a sliver for each side unless the game is decided', () => {
  assert.equal(whiteBarPercent(null), 50)
  assert.equal(whiteBarPercent({ win_chance: 1, mate: 4 }), 98)
  assert.equal(whiteBarPercent({ win_chance: 1, mate: 0, terminal: true }), 100)
})

test('view shows the reviewed ply, or the latest known eval while analysing', () => {
  let evaluations = {}
  evaluations = applyEvaluation(evaluations, { ply: 0, cp: 20 })
  evaluations = applyEvaluation(evaluations, { ply: 1, cp: 35 })
  const plies = [{}, {}]

  assert.deepEqual(evaluationForView(evaluations, plies, 0), { ply: 1, cp: 35, stale: false })
  // Live position (ply 2) is not analysed yet: fall back to ply 1, flagged stale.
  assert.deepEqual(evaluationForView(evaluations, plies, null), { ply: 1, cp: 35, stale: true })
  assert.equal(evaluationForView({}, plies, null), null)
})
