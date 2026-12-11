import { useEffect, useState } from 'react'

const STORAGE_KEY = 'chessharness.showEvalBar'

/** Per-browser on/off preference for the evaluation bar (defaults to on). */
export function useEvalBarPreference() {
  const [show, setShow] = useState(() => {
    try {
      return localStorage.getItem(STORAGE_KEY) !== '0'
    } catch {
      return true
    }
  })

  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY, show ? '1' : '0')
    } catch {
      // Storage can be unavailable (private mode); the toggle still works.
    }
  }, [show])

  return [show, setShow]
}
