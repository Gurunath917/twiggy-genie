import { useEffect } from "react";

const DEFAULT_TITLE = "Twiggy Genie — Food for your table";

/**
 * Sets a lightweight route-specific document title without exposing sensitive values.
 */
export function useDocumentTitle(title: string): void {
  useEffect(() => {
    const prev = document.title;
    document.title = title || DEFAULT_TITLE;
    return () => {
      document.title = prev;
    };
  }, [title]);
}
