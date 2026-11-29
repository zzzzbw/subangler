// 列表页共用的 URL 查询状态：搜索防抖写回、页码越界回退、翻页与参数更新。
// Videos / Candidates 两页的这部分逻辑原本逐字重复，统一在此维护。
import { useCallback, useEffect, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'

export function useUrlQuery({ pageSizes, defaultPageSize, totalPages }: {
  pageSizes: number[]
  defaultPageSize: number
  /** 数据加载后得到的总页数；0 表示尚未加载，不做越界回退。 */
  totalPages: number
}) {
  const [params, setParams] = useSearchParams()
  const qParam = params.get('q') || ''
  const page = Math.max(1, Number(params.get('page')) || 1)
  const pageSize = pageSizes.includes(Number(params.get('size')))
    ? Number(params.get('size')) : defaultPageSize

  // 搜索框本地值 + 防抖写回 URL，避免每敲一个字就请求一次。
  const [searchInput, setSearchInput] = useState(qParam)
  const paramsRef = useRef(params)
  paramsRef.current = params
  const qParamRef = useRef(qParam)
  qParamRef.current = qParam
  useEffect(() => { setSearchInput(qParam) }, [qParam])
  useEffect(() => {
    if (searchInput === qParamRef.current) return
    const timer = setTimeout(() => {
      const p = new URLSearchParams(paramsRef.current)
      const value = searchInput.trim()
      if (value) p.set('q', value); else p.delete('q')
      p.delete('page') // 搜索条件变化回到第一页
      setParams(p)
    }, 300)
    return () => clearTimeout(timer)
  }, [searchInput, setParams])

  // 数据变化后页码越界则回到最后一页。
  useEffect(() => {
    if (totalPages > 0 && page > totalPages) {
      const p = new URLSearchParams(params)
      p.set('page', String(totalPages))
      setParams(p)
    }
  }, [totalPages, page, params, setParams])

  const updateParam = useCallback((key: string, value: string) => {
    const p = new URLSearchParams(params)
    if (value) p.set(key, value); else p.delete(key)
    p.delete('page')
    setParams(p)
  }, [params, setParams])

  const goPage = useCallback((next: number) => {
    const p = new URLSearchParams(params)
    p.set('page', String(Math.max(1, Math.min(next, totalPages || 1))))
    setParams(p)
  }, [params, totalPages, setParams])

  return {
    params, setParams, qParam, page, pageSize,
    searchInput, setSearchInput, updateParam, goPage,
  }
}
