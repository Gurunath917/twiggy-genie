import type { ReactNode } from "react";

/**
 * Restricted safe renderer for assistant prose and bounded Markdown tables.
 *
 * Security guarantees:
 * - Never uses dangerouslySetInnerHTML or innerHTML.
 * - Never renders raw HTML, scripts, images, links, or arbitrary URLs.
 * - Splits paragraphs on blank lines, preserves single newlines, allows only
 *   literal **bold** spans containing plain-text children, and supports strict
 *   bounded pipe tables rendered strictly as semantic React JSX table elements.
 * - Malformed, incomplete, or oversized tables preserve their original text verbatim.
 */
export const MAX_TABLE_COLUMNS = 8;
export const MAX_TABLE_BODY_ROWS = 30;
const MAX_TABLES_PER_MESSAGE = 10;

type CellAlignment = "left" | "center" | "right" | undefined;

type ParsedBlock =
  | { kind: "paragraph"; lines: string[] }
  | {
      kind: "table";
      headers: string[];
      alignments: CellAlignment[];
      rows: string[][];
    };

const SEPARATOR_CELL_RE = /^:?-{3,}:?$/;
const NUMERIC_CELL_RE = /^(?:₹\s*\d[\d,]*(?:\.\d+)?|\d+(?:\.\d+)?(?:\s*(?:min|%|\/\d+))?)$/;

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

function splitTableRow(line: string): string[] | null {
  const trimmed = line.trim();
  if (!trimmed.includes("|")) return null;

  const hasLeadingPipe = trimmed.startsWith("|");
  let hasTrailingPipe = false;
  if (trimmed.endsWith("|")) {
    let backslashes = 0;
    for (let k = trimmed.length - 2; k >= 0 && trimmed[k] === "\\"; k -= 1) {
      backslashes += 1;
    }
    hasTrailingPipe = backslashes % 2 === 0;
  }

  const parts: string[] = [];
  let current = "";
  for (let i = 0; i < trimmed.length; i += 1) {
    const ch = trimmed[i];
    if (ch === "\\" && i + 1 < trimmed.length && trimmed[i + 1] === "|") {
      current += "|";
      i += 1;
    } else if (ch === "|") {
      parts.push(current);
      current = "";
    } else {
      current += ch;
    }
  }
  parts.push(current);

  if (hasLeadingPipe) parts.shift();
  if (hasTrailingPipe) parts.pop();

  if (parts.length === 0) return null;
  if (parts.length === 1 && !(hasLeadingPipe && hasTrailingPipe)) return null;

  return parts.map((cell) => cell.trim());
}

function parseSeparatorRow(line: string, expectedCols: number): CellAlignment[] | null {
  if (expectedCols < 1 || expectedCols > MAX_TABLE_COLUMNS) return null;
  const cells = splitTableRow(line);
  if (!cells || cells.length !== expectedCols) return null;

  const alignments: CellAlignment[] = [];
  for (const cell of cells) {
    if (!SEPARATOR_CELL_RE.test(cell)) return null;
    const left = cell.startsWith(":");
    const right = cell.endsWith(":");
    if (left && right) {
      alignments.push("center");
    } else if (right) {
      alignments.push("right");
    } else if (left) {
      alignments.push("left");
    } else {
      alignments.push(undefined);
    }
  }
  return alignments;
}

function parseBlocks(text: string): ParsedBlock[] {
  const lines = text.replace(/\r\n?/g, "\n").split("\n");
  const blocks: ParsedBlock[] = [];
  let paraLines: string[] = [];
  let tablesSeen = 0;

  const flushParagraph = () => {
    if (paraLines.length > 0) {
      blocks.push({ kind: "paragraph", lines: paraLines });
      paraLines = [];
    }
  };

  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.trim() === "") {
      flushParagraph();
      i += 1;
      continue;
    }

    if (i + 1 < lines.length && tablesSeen < MAX_TABLES_PER_MESSAGE) {
      const headerCells = splitTableRow(line);
      if (
        headerCells &&
        headerCells.length >= 1 &&
        headerCells.length <= MAX_TABLE_COLUMNS
      ) {
        const alignments = parseSeparatorRow(lines[i + 1], headerCells.length);
        if (alignments) {
          const rows: string[][] = [];
          let j = i + 2;
          let malformed = false;

          while (j < lines.length && lines[j].trim() !== "") {
            const candidate = lines[j];
            if (!candidate.includes("|")) {
              break;
            }
            const parsedRow = splitTableRow(candidate);
            if (!parsedRow || parsedRow.length !== headerCells.length) {
              malformed = true;
              j += 1;
              continue;
            }
            rows.push(parsedRow);
            j += 1;
          }

          if (
            !malformed &&
            rows.length >= 1 &&
            rows.length <= MAX_TABLE_BODY_ROWS
          ) {
            flushParagraph();
            blocks.push({
              kind: "table",
              headers: headerCells,
              alignments,
              rows,
            });
            tablesSeen += 1;
            i = j;
            continue;
          }

          // Malformed, incomplete (0 body rows), or oversized: preserve verbatim lines safely.
          for (let k = i; k < j; k += 1) {
            paraLines.push(lines[k]);
          }
          i = j;
          continue;
        }
      }
    }

    paraLines.push(line);
    i += 1;
  }

  flushParagraph();
  return blocks;
}

function alignClassName(alignment: CellAlignment): string | undefined {
  if (alignment === "center") return "is-center";
  if (alignment === "right") return "is-right";
  return undefined;
}

export function SafeMessageText({ text }: { text: string }) {
  const blocks = parseBlocks(text);
  if (blocks.length === 0) {
    return null;
  }

  const totalTables = blocks.filter((b) => b.kind === "table").length;
  let tableIdx = 0;

  return (
    <div className="tg-genie-prose">
      {blocks.map((block, bIdx) => {
        if (block.kind === "paragraph") {
          return (
            <p key={`p-${bIdx}`}>
              {block.lines.map((line, lIdx) => (
                <span key={`l-${bIdx}-${lIdx}`}>
                  {lIdx > 0 && <br />}
                  {renderInlineBold(line, `p-${bIdx}-l-${lIdx}`)}
                </span>
              ))}
            </p>
          );
        }

        tableIdx += 1;
        const label =
          totalTables === 1
            ? "Assistant response table"
            : `Assistant response table ${tableIdx}`;

        return (
          <div
            key={`t-${bIdx}`}
            className="tg-genie-table-wrap"
            role="region"
            aria-label={label}
            tabIndex={0}
          >
            <table className="tg-genie-table">
              <thead>
                <tr>
                  {block.headers.map((header, cIdx) => (
                    <th
                      key={`th-${bIdx}-${cIdx}`}
                      scope="col"
                      className={alignClassName(block.alignments[cIdx])}
                    >
                      {renderInlineBold(header, `th-${bIdx}-${cIdx}`)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {block.rows.map((row, rIdx) => (
                  <tr key={`tr-${bIdx}-${rIdx}`}>
                    {row.map((cell, cIdx) => {
                      const classes = [
                        alignClassName(block.alignments[cIdx]),
                        NUMERIC_CELL_RE.test(cell) ? "num" : undefined,
                      ]
                        .filter(Boolean)
                        .join(" ");
                      return (
                        <td
                          key={`td-${bIdx}-${rIdx}-${cIdx}`}
                          className={classes || undefined}
                        >
                          {renderInlineBold(cell, `td-${bIdx}-${rIdx}-${cIdx}`)}
                        </td>
                      );
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        );
      })}
    </div>
  );
}
