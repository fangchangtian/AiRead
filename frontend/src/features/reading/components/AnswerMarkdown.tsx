import { Fragment, type ReactNode } from 'react'
import { marked, type Token, type Tokens } from 'marked'
import type { BookCitation, Turn } from '../types'
import { CitationLink } from './CitationLink'

export function AnswerMarkdown({ turn, onCitation }: {
  turn: Turn
  onCitation: (citation: BookCitation) => void
}) {
  const byId = new Map(turn.citations.map(citation => [citation.citation_id, citation]))
  const inlineIds = new Set<string>()

  function renderText(text: string) {
    return text.split(/(\[C\d+\])/g).map((part, index) => {
      const citation = index % 2 ? byId.get(part.slice(1, -1)) : undefined
      if (!citation) return part
      inlineIds.add(citation.citation_id)
      return <CitationLink key={index} citation={citation} onChoose={onCitation} inline />
    })
  }

  function renderTokens(tokens: Token[] = []): ReactNode {
    return tokens.map((token, index) => <Fragment key={index}>{renderToken(token)}</Fragment>)
  }

  function cells(row: Tokens.TableCell[]) {
    return row.map((cell, index) => {
      const Cell = cell.header ? 'th' : 'td'
      return <Cell key={index} style={{ textAlign: cell.align ?? 'left' }}>{renderTokens(cell.tokens)}</Cell>
    })
  }

  // Only emit supported React elements. Source URLs come exclusively from CitationLink.
  function renderToken(token: Token): ReactNode {
    switch (token.type) {
      case 'space': case 'def': return null
      case 'text': return token.tokens ? renderTokens(token.tokens) : renderText(token.text)
      case 'paragraph': return <p>{renderTokens(token.tokens)}</p>
      case 'heading': {
        const Heading = token.depth <= 2 ? 'h2' : 'h3'
        return <Heading>{renderTokens(token.tokens)}</Heading>
      }
      case 'strong': return <strong>{renderTokens(token.tokens)}</strong>
      case 'em': return <em>{renderTokens(token.tokens)}</em>
      case 'br': return <br />
      case 'hr': return <hr />
      case 'blockquote': return <blockquote>{renderTokens(token.tokens)}</blockquote>
      case 'list': return token.ordered
        ? <ol start={Number(token.start)}>{renderTokens(token.items)}</ol>
        : <ul>{renderTokens(token.items)}</ul>
      case 'list_item': return <li>{renderTokens(token.tokens)}</li>
      case 'link': case 'image': return renderTokens(token.tokens)
      case 'table': return <div className="answer-table" tabIndex={0}>
        <table>
          <thead><tr>{cells(token.header)}</tr></thead>
          <tbody>{token.rows.map((row: Tokens.TableCell[], index: number) =>
            <tr key={index}>{cells(row)}</tr>)}</tbody>
        </table>
      </div>
      default: return 'text' in token ? token.text : token.raw
    }
  }

  const body = turn.answer_format === 'markdown'
    ? <div className="answer-markdown">{renderTokens(marked.lexer(turn.answer, { gfm: true }))}</div>
    : <p>{renderText(turn.answer)}</p>
  const extra = turn.citations.filter(citation => !inlineIds.has(citation.citation_id))
  return <>
    {body}
    {extra.length > 0 && <div className="citations" aria-label="回答的引用">
      {extra.map(citation => (
        <CitationLink key={citation.citation_id} citation={citation} onChoose={onCitation} />
      ))}
    </div>}
  </>
}
