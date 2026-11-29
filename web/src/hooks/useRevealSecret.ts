// 敏感凭证「显示/隐藏」：草稿已是明文则直接切换，否则按需从后端取回明文。
// Providers 与 Settings 两页原本各写一份 toggleReveal，统一在此维护。
import { useCallback, useState } from 'react'
import { api } from '../api'

export function useRevealSecret() {
  /** key -> 明文；key 存在表示已展开显示。 */
  const [revealed, setRevealed] = useState<Record<string, string>>({})

  const isRevealed = useCallback((key: string) => revealed[key] !== undefined, [revealed])
  const revealValue = useCallback((key: string) => revealed[key], [revealed])

  /** 收起显示（隐藏明文）。 */
  const hideReveal = useCallback((key: string) => {
    setRevealed((prev) => { const next = { ...prev }; delete next[key]; return next })
  }, [])

  /** 用户重新输入后清除已展开的明文，避免用旧明文覆盖新草稿。 */
  const clearReveal = useCallback((key: string) => {
    setRevealed((prev) => { const next = { ...prev }; delete next[key]; return next })
  }, [])

  /** 展开全部清除（重新加载/切换面板时）。 */
  const resetReveal = useCallback(() => setRevealed({}), [])

  /**
   * 切换显示状态：
   * - 已展开 -> 收起；
   * - 草稿已是明文（不含掩码）-> 直接用草稿；
   * - 否则 -> 调 /api/config/reveal 从后端取明文。
   * 返回本次要显示的明文，供调用方按需处理（如测试凭证）。
   */
  const toggleReveal = useCallback(async (
    key: string,
    draftValue: string,
    onError?: (message: string) => void,
  ): Promise<string | null> => {
    if (revealed[key] !== undefined) {
      hideReveal(key)
      return null
    }
    const current = String(draftValue ?? '')
    if (current && !current.includes('****')) {
      setRevealed((prev) => ({ ...prev, [key]: current }))
      return current
    }
    try {
      const r = await api.post<{ value: string }>('/api/config/reveal', { key })
      const value = r.value || ''
      setRevealed((prev) => ({ ...prev, [key]: value }))
      return value
    } catch (e) {
      onError?.((e as Error).message)
      return null
    }
  }, [revealed, hideReveal])

  return {
    isRevealed, revealValue, toggleReveal, hideReveal, clearReveal, resetReveal,
  }
}
