import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { Button } from "../components/ui/Button";
import { Dialog } from "../components/ui/Dialog";
import { EmptyState, ErrorState } from "../components/ui/Feedback";
import { InputField } from "../components/ui/Fields";
import { FoodImage } from "../components/ui/FoodImage";

describe("Shared UI components", () => {
  it("disables Button and sets aria-busy while loading", () => {
    render(
      <Button variant="primary" loading>
        Saving
      </Button>,
    );
    const btn = screen.getByRole("button", { name: "Saving" });
    expect(btn).toBeDisabled();
    expect(btn).toHaveAttribute("aria-busy", "true");
  });

  it("associates InputField hints, errors, and password toggle cleanly", () => {
    render(
      <InputField
        id="pw"
        label="Password"
        type="password"
        passwordToggle
        hint="At least 8 characters"
        error="Too short"
        defaultValue="abc"
      />,
    );
    const input = screen.getByLabelText("Password");
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(input).toHaveAttribute("aria-describedby", "pw-hint pw-error");
    fireEvent.click(screen.getByRole("button", { name: "Show password" }));
    expect(input).toHaveAttribute("type", "text");
  });

  it("uses native <dialog> without redundant role=dialog or aria-modal attributes", () => {
    const onClose = vi.fn();
    render(
      <Dialog open onClose={onClose} title="Switch kitchen">
        <p>Body</p>
      </Dialog>,
    );
    const dlg = screen.getByRole("dialog", { name: "Switch kitchen" });
    expect(dlg.tagName).toBe("DIALOG");
    expect(dlg).not.toHaveAttribute("role");
    expect(dlg).not.toHaveAttribute("aria-modal");
    fireEvent.click(screen.getByRole("button", { name: "Close Switch kitchen" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("renders accessible empty and error states", () => {
    render(
      <>
        <EmptyState title="Nothing yet" message="Try adding an item." />
        <ErrorState title="Could not load" message="Please retry." />
      </>,
    );
    expect(screen.getByRole("status")).toHaveTextContent("Nothing yet");
    expect(screen.getByRole("alert")).toHaveTextContent("Could not load");
  });

  it("falls back gracefully when a FoodImage fails to load", () => {
    render(
      <FoodImage
        src="/missing.webp"
        alt="South Indian category"
        width={720}
        height={540}
        fallbackLabel="Image unavailable"
      />,
    );
    fireEvent.error(screen.getByRole("img", { name: "South Indian category" }));
    expect(screen.getByRole("img", { name: "South Indian category" })).toHaveTextContent(
      "Image unavailable",
    );
  });
});
