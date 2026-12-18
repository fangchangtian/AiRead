import type { BookCitation, Citation } from '../types'

export function CitationLink({ citation, onChoose, inline = false }: {
  citation: Citation
  onChoose: (citation: BookCitation) => void
  inline?: boolean
}) {
  if (citation.source === 'web') {
    const label = '网页来源 · ' + citation.title
    const content = inline ? '[' + citation.citation_id + ' · 网页]' : label
    if (!/^https?:\/\//i.test(citation.url)) return <span>{content}</span>
    return <a className={inline ? 'citation-link citation-inline' : 'citation-link'} href={citation.url}
      target="_blank" rel="noopener noreferrer" aria-label={label} title={citation.title}>{content}</a>
  }
  const reference = citation.page_start !== null ? '第 ' + citation.page_start + ' 页'
    : citation.heading_path.at(-1) || '原文段落'
  return (
    <button className={inline ? 'citation-link citation-inline' : 'citation-link'} type="button"
      aria-label={'查看引用 ' + citation.citation_id + '，' + reference} onClick={() => onChoose(citation)}>
      {inline ? '[' + citation.citation_id + ']' : <><span>{citation.citation_id}</span>{reference}<span aria-hidden="true"> ↗</span></>}
    </button>
  )
}
