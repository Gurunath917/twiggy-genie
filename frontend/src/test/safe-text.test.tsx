import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  MAX_TABLE_BODY_ROWS,
  MAX_TABLE_COLUMNS,
  SafeMessageText,
} from "../utils/safeText";

// Exact six-dish live response captured during M7.5C.2A.5.
const LIVE_M75C2A5_RESPONSE = [
  "Here are some vegetarian dishes that are currently **available in Pune** and are priced **under\u202f₹300** (all from\u202f**Masala Kitchen\u202f17**, which is open right now):",
  "",
  "| Dish | Price | Spice level (1‑5) | Notes |",
  "|------|-------|-------------------|-------|",
  "| **Kadai Paneer (Special)** | ₹228 | 3 | Creamy paneer in a mildly spicy tomato‑onion gravy |",
  "| **Aloo Paratha (Combo)** | ₹228 | 2 | Stuffed potato flatbread served with butter & pickle |",
  "| **Chole Bhature (Combo)** | ₹228 | 3 | Spicy chickpea curry with fluffy fried bhature |",
  "| **Jeera Rice** | ₹286 | 1 | Fragrant cumin‑seasoned rice (Jain‑friendly) |",
  "| **Dal Makhani** | ₹286 | 2 | Rich lentil‑bean stew (contains dairy) |",
  "| **Paneer Butter Masala (Combo)** | ₹286 | 2 | Silky tomato‑butter sauce with paneer (Jain‑friendly) |",
  "",
  "All of these items are **vegetarian** and fall within your ₹300 budget per dish.",
  "",
  "Would you like to add any of these to your cart, or see more options from another restaurant? Let me know which dish(s) you’d like!",
].join("\n");

describe("SafeMessageText bounded Markdown table rendering", () => {
  it("renders the M7.5C.2A.5 six-dish response with semantic table, headers, bold cells, numeric classes, and surrounding paragraphs", () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const { container } = render(<SafeMessageText text={LIVE_M75C2A5_RESPONSE} />);

    const region = screen.getByRole("region", { name: "Assistant response table" });
    expect(region).toHaveAttribute("tabindex", "0");

    const table = within(region).getByRole("table");
    const headers = within(table).getAllByRole("columnheader");
    expect(headers.map((h) => h.textContent)).toEqual([
      "Dish",
      "Price",
      "Spice level (1‑5)",
      "Notes",
    ]);
    headers.forEach((h) => expect(h).toHaveAttribute("scope", "col"));

    const bodyGroups = table.querySelectorAll("tbody tr");
    expect(bodyGroups).toHaveLength(6);

    const firstRowCells = within(bodyGroups[0] as HTMLElement).getAllByRole("cell");
    expect(firstRowCells[0].querySelector("strong")?.textContent).toBe("Kadai Paneer (Special)");
    expect(firstRowCells[1]).toHaveTextContent("₹228");
    expect(firstRowCells[1]).toHaveClass("num");
    expect(firstRowCells[2]).toHaveTextContent("3");
    expect(firstRowCells[2]).toHaveClass("num");
    expect(firstRowCells[3]).toHaveTextContent("Creamy paneer in a mildly spicy tomato‑onion gravy");

    // Surrounding paragraphs preserved cleanly with inline bold.
    expect(screen.getByText(/Masala Kitchen/)).toBeInTheDocument();
    expect(screen.getByText(/within your ₹300 budget per dish/)).toBeInTheDocument();
    expect(screen.getByText(/Would you like to add any of these to your cart/)).toBeInTheDocument();
    expect(container.querySelectorAll("p")).toHaveLength(3);
    expect(fetchSpy).not.toHaveBeenCalled();
    fetchSpy.mockRestore();
  });

  it("supports optional outer pipes, alignment markers, escaped pipes, and multiple tables", () => {
    const md = [
      "Intro paragraph.",
      "",
      "Dish | Price | Rating",
      ":--- | ---: | :---:",
      "Masala \\| Special | ₹200 | 4.6",
      "Dal Tadka | ₹180 | 4.4",
      "",
      "Second summary:",
      "",
      "| Kitchen | Status |",
      "| --- | --- |",
      "| **Spice Hub** | Open |",
    ].join("\n");

    render(<SafeMessageText text={md} />);
    const regions = screen.getAllByRole("region", { name: /Assistant response table/i });
    expect(regions).toHaveLength(2);
    expect(regions[0]).toHaveAttribute("aria-label", "Assistant response table 1");
    expect(regions[1]).toHaveAttribute("aria-label", "Assistant response table 2");

    const t1 = within(regions[0]).getByRole("table");
    const h1 = within(t1).getAllByRole("columnheader");
    expect(h1[1]).toHaveClass("is-right");
    expect(h1[2]).toHaveClass("is-center");
    const r1 = within(t1).getAllByRole("cell");
    expect(r1[0]).toHaveTextContent("Masala | Special");
    expect(r1[1]).toHaveClass("is-right", "num");
    expect(r1[2]).toHaveClass("is-center", "num");

    const t2 = within(regions[1]).getByRole("table");
    expect(within(t2).getByText("Spice Hub").tagName).toBe("STRONG");
  });

  it("falls back safely to literal text for invalid separator, mismatched columns, incomplete streamed tables, and oversized tables", () => {
    // Invalid separator row
    const badSep = "| A | B |\n| === | === |\n| 1 | 2 |";
    const r1 = render(<SafeMessageText text={badSep} />);
    expect(r1.queryByRole("table")).not.toBeInTheDocument();
    expect(r1.container.textContent).toContain("| === | === |");
    r1.unmount();

    // Inconsistent column count
    const mismatch = "| A | B | C |\n| --- | --- | --- |\n| 1 | 2 |";
    const r2 = render(<SafeMessageText text={mismatch} />);
    expect(r2.queryByRole("table")).not.toBeInTheDocument();
    expect(r2.container.textContent).toContain("| 1 | 2 |");
    r2.unmount();

    // Incomplete streamed table (header + separator only, 0 body rows)
    const streaming = "| Dish | Price |\n| --- | --- |";
    const r3 = render(<SafeMessageText text={streaming} />);
    expect(r3.queryByRole("table")).not.toBeInTheDocument();
    expect(r3.container.textContent).toContain("| Dish | Price |");
    r3.unmount();

    // Oversized columns (> MAX_TABLE_COLUMNS)
    const tooManyCols = [
      `| ${Array.from({ length: MAX_TABLE_COLUMNS + 1 }, (_, i) => `C${i}`).join(" | ")} |`,
      `| ${Array.from({ length: MAX_TABLE_COLUMNS + 1 }, () => "---").join(" | ")} |`,
      `| ${Array.from({ length: MAX_TABLE_COLUMNS + 1 }, (_, i) => `${i}`).join(" | ")} |`,
    ].join("\n");
    const r4 = render(<SafeMessageText text={tooManyCols} />);
    expect(r4.queryByRole("table")).not.toBeInTheDocument();
    expect(r4.container.textContent).toContain(`C${MAX_TABLE_COLUMNS}`);
    r4.unmount();

    // Oversized body rows (> MAX_TABLE_BODY_ROWS)
    const tooManyRows = [
      "| Dish | Price |",
      "| --- | --- |",
      ...Array.from({ length: MAX_TABLE_BODY_ROWS + 1 }, (_, i) => `| Dish ${i} | ₹${100 + i} |`),
    ].join("\n");
    const r5 = render(<SafeMessageText text={tooManyRows} />);
    expect(r5.queryByRole("table")).not.toBeInTheDocument();
    expect(r5.container.textContent).toContain(`Dish ${MAX_TABLE_BODY_ROWS}`);
    r5.unmount();
  });

  it("renders HTML, script tags, event handlers, and malicious links strictly as inert text", () => {
    const xss = [
      "| Dish | Link |",
      "| --- | --- |",
      "| <script>alert(1)</script> | [Click](javascript:alert(1)) |",
      "| <img src=x onerror=alert(2)> | https://evil.example/payload |",
    ].join("\n");

    const { container } = render(<SafeMessageText text={xss} />);
    expect(container.querySelector("script")).not.toBeInTheDocument();
    expect(container.querySelector("img")).not.toBeInTheDocument();
    expect(container.querySelector("a")).not.toBeInTheDocument();
    expect(screen.getByText("<script>alert(1)</script>")).toBeInTheDocument();
    expect(screen.getByText("[Click](javascript:alert(1))")).toBeInTheDocument();
    expect(screen.getByText("<img src=x onerror=alert(2)>")).toBeInTheDocument();
  });

  it("preserves existing plain text, line breaks, and bold rendering with empty-text guard", () => {
    const { container, rerender } = render(
      <SafeMessageText text={"Line one\n**Bold line**\n\nSecond paragraph"} />
    );
    expect(container.querySelectorAll("p")).toHaveLength(2);
    expect(container.querySelectorAll("br")).toHaveLength(1);
    expect(screen.getByText("Bold line").tagName).toBe("STRONG");

    rerender(<SafeMessageText text={"   \n\n  "} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("closes a valid table cleanly if prose without pipes follows immediately", () => {
    const md = "| Dish | Price |\n| --- | --- |\n| Dosa | ₹150 |\nPrices are per dish.";
    const { container } = render(<SafeMessageText text={md} />);
    expect(screen.getByRole("table")).toBeInTheDocument();
    expect(container.querySelector("p")?.textContent).toBe("Prices are per dish.");
  });
});
