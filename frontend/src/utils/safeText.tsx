import type { ReactNode } from "react";

/**
 * Restricted safe plain-text renderer for assistant prose.
 *
 * Security guarantees:
 * - Never uses dangerouslySetInnerHTML.
 * - Never renders raw HTML, scripts, images, links, or arbitrary URLs.
 * - Splits paragraphs on blank lines, preserves single newlines, and allows
 *   only literal **bold** spans containing plain text children.
 */
function renderInlineBold(line: string, keyPrefix: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  const pattern = /\*\*([^*]+)\*\*/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let idx = 0;

  while ((match = pattern.exec(line)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(line.slice(lastIndex, match.index));
    }
    nodes.push(<strong key={`${keyPrefix}-b-${idx}`}>{match[1]}</strong>);
    lastIndex = pattern.lastIndex;
    idx += 1;
  }

  if (lastIndex < line.length) {
    nodes.push(line.slice(lastIndex));
  }
  return nodes;
}

export function SafeMessageText({ text }: { text: string }) {
  const normalized = text.replace(/\r\n?/g, "\n");
  const paragraphs = normalized
    .split(/\n{2,}/)
    .map((p) => p.trim())
    .filter(Boolean);

  if (paragraphs.length === 0) {
    return null;
  }

  return (
    <div className="tg-genie-prose">
      {paragraphs.map((para, pIdx) => {
        const lines = para.split("\n");
        return (
          <p key={`p-${pIdx}`}>
            {lines.map((line, lIdx) => (
              <span key={`l-${pIdx}-${lIdx}`}>
                {lIdx > 0 && <br />}
                {renderInlineBold(line, `p-${pIdx}-l-${lIdx}`)}
              </span>
            ))}
          </p>
        );
      })}
    </div>
  );
}
