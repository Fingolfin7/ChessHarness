import { formatEvaluation, whiteBarPercent } from '../utils/evaluation.js'

/**
 * Vertical lichess-style evaluation bar. White fills from the bottom
 * (from the top when the board is flipped); the score label sits at the end
 * of whichever side is ahead.
 */
export default function EvalBar({ evaluation, flipped = false }) {
  const whitePct = whiteBarPercent(evaluation)
  const label = formatEvaluation(evaluation)
  const whiteAhead = whitePct >= 50
  // The label sits on White's end when White is ahead, else on Black's end.
  const labelAtBottom = whiteAhead !== flipped
  const title = evaluation
    ? [
        `Evaluation ${label}`,
        evaluation.depth ? `depth ${evaluation.depth}` : null,
        evaluation.best_move_san ? `best ${evaluation.best_move_san}` : null,
      ].filter(Boolean).join(' · ')
    : 'Waiting for Stockfish...'

  return (
    <div
      className={`eval-bar${flipped ? ' eval-bar--flipped' : ''}${evaluation?.stale ? ' eval-bar--stale' : ''}`}
      title={title}
      role="meter"
      aria-label="Stockfish evaluation"
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={Math.round(whitePct)}
      aria-valuetext={label || 'pending'}
    >
      <div className="eval-bar-white" style={{ height: `${whitePct}%` }} />
      <div className="eval-bar-ticks" aria-hidden="true">
        {[1, 2, 3, 4, 5, 6, 7].map(i => (
          <span key={i} className={i === 4 ? 'eval-bar-mid' : ''} style={{ top: `${i * 12.5}%` }} />
        ))}
      </div>
      {label && (
        <span
          className={`eval-bar-label ${labelAtBottom ? 'eval-bar-label--bottom' : 'eval-bar-label--top'} ${whiteAhead ? 'eval-bar-label--on-white' : 'eval-bar-label--on-black'}`}
        >
          {label}
        </span>
      )}
    </div>
  )
}

/** One-line engine summary shown under the board. */
export function EvalSummary({ evaluation }) {
  if (!evaluation) {
    return <div className="eval-summary eval-summary--pending">Stockfish is analysing...</div>
  }
  return (
    <div className={`eval-summary${evaluation.stale ? ' eval-summary--pending' : ''}`}>
      <span className="eval-summary-score">{formatEvaluation(evaluation)}</span>
      {evaluation.terminal
        ? <span>Game over</span>
        : (
          <>
            {evaluation.depth > 0 && <span>Stockfish · depth {evaluation.depth}</span>}
            {!evaluation.stale && evaluation.best_move_san && (
              <span>Best: <strong>{evaluation.best_move_san}</strong></span>
            )}
          </>
        )}
      {evaluation.stale && <span className="eval-summary-note">analysing...</span>}
    </div>
  )
}
