/**
 * Helpers for engine evaluations streamed as EvaluationEvent.
 *
 * `evaluations` maps ply -> evaluation, where ply 0 is the starting position
 * and plies[i] (the i-th move) leads to ply i + 1. Scores are White-relative.
 */

export function applyEvaluation(evaluations, event) {
  if (typeof event?.ply !== 'number') return evaluations
  return { ...(evaluations || {}), [event.ply]: event }
}

/**
 * Evaluation to show for the current view: the reviewed ply, or the live
 * position. While the newest position is still being analysed, keep showing
 * the latest known evaluation (flagged as stale) so the bar doesn't jump.
 */
export function evaluationForView(evaluations, plies, viewIndex) {
  if (!evaluations) return null
  const target = viewIndex === null || viewIndex === undefined ? plies.length : viewIndex + 1
  if (evaluations[target]) return { ...evaluations[target], stale: false }
  for (let ply = target - 1; ply >= 0; ply--) {
    if (evaluations[ply]) return { ...evaluations[ply], stale: true }
  }
  return null
}

export function hasEvaluations(evaluations) {
  return !!evaluations && Object.keys(evaluations).length > 0
}

/** Short lichess-style label: "+0.4", "-2.1", "#3", "#-2", "1-0". */
export function formatEvaluation(evaluation) {
  if (!evaluation) return ''
  const { cp, mate } = evaluation
  if (mate === 0) return evaluation.win_chance >= 0.5 ? '1-0' : '0-1'
  if (typeof mate === 'number') return mate > 0 ? `#${mate}` : `#-${Math.abs(mate)}`
  if (typeof cp === 'number') {
    const pawns = cp / 100
    if (Math.abs(pawns) < 0.05) return '0.0'
    return `${pawns > 0 ? '+' : ''}${pawns.toFixed(1)}`
  }
  return ''
}

/** White's share of the bar in percent, clamped so neither side vanishes mid-game. */
export function whiteBarPercent(evaluation) {
  if (!evaluation) return 50
  const pct = (evaluation.win_chance ?? 0.5) * 100
  if (evaluation.terminal || evaluation.mate === 0) return pct
  return Math.min(98, Math.max(2, pct))
}
