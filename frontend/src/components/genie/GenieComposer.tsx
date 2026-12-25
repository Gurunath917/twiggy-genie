import { useEffect, useRef, type FormEvent, type KeyboardEvent } from "react";
import { MAX_CHAT_MESSAGE_CHARS } from "../../api/chat";
import { Button } from "../ui/Button";
import { ArrowUpIcon, StopIcon } from "../ui/Icons";

export interface GenieComposerProps {
  value: string;
  onChange: (next: string) => void;
  onSubmit: (text: string) => void;
  onStop: () => void;
  isBusy: boolean;
  error: string | null;
  composerRef?: React.RefObject<HTMLTextAreaElement>;
}

const MAX_COMPOSER_HEIGHT_PX = 140;

/**
 * Accessible multiline Genie composer.
 * - Auto-growing height capped cleanly (progressive `field-sizing: content` + JS fallback).
 * - Enter submits; Shift+Enter inserts newline.
 * - IME-safe (`isComposing` and `keyCode === 229`).
 * - Enforces backend MAX_CHAT_MESSAGE_CHARS (2,000) and nonblank validation.
 * - Disables duplicate send while busy and exposes Stop control.
 * - Intentionally omits voice, microphone, image, or attachment controls.
 */
export function GenieComposer({
  value,
  onChange,
  onSubmit,
  onStop,
  isBusy,
  error,
  composerRef,
}: GenieComposerProps) {
  const internalRef = useRef<HTMLTextAreaElement>(null);
  const textareaRef = composerRef ?? internalRef;

  const trimmedLength = value.trim().length;
  const overLimit = trimmedLength > MAX_CHAT_MESSAGE_CHARS;
  const canSend = !isBusy && trimmedLength > 0 && !overLimit;

  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, MAX_COMPOSER_HEIGHT_PX)}px`;
  }, [value, textareaRef]);

  const handleFormSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!canSend) return;
    onSubmit(value);
  };

  const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.nativeEvent.isComposing || e.keyCode === 229) {
      return;
    }
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      if (canSend) {
        onSubmit(value);
      }
    }
  };

  const showCounter = value.length >= 1800 || overLimit;
  const errorId = "genie-composer-error";
  const hintId = "genie-composer-hint";

  return (
    <form className="tg-genie-composer-form" onSubmit={handleFormSubmit} noValidate>
      {error && (
        <p id={errorId} className="tg-field-error tg-genie-composer-err" role="alert">
          {error}
        </p>
      )}
      {overLimit && !error && (
        <p id={errorId} className="tg-field-error tg-genie-composer-err" role="alert">
          Keep your message under {MAX_CHAT_MESSAGE_CHARS.toLocaleString("en-IN")} characters.
        </p>
      )}

      <div className="tg-genie-composer-box">
        <label htmlFor="genie-composer-input" className="visually-hidden">
          Ask Genie about food, menus, your basket, or orders
        </label>
        <textarea
          ref={textareaRef}
          id="genie-composer-input"
          className="tg-genie-textarea"
          rows={1}
          value={value}
          placeholder="Tell Genie what you're craving, a budget, or ask about your basket..."
          aria-invalid={Boolean(error || overLimit) || undefined}
          aria-describedby={error || overLimit ? `${hintId} ${errorId}` : hintId}
          onChange={(e) => onChange(e.target.value)}
          onKeyDown={handleKeyDown}
        />

        <div className="tg-genie-composer-actions">
          {isBusy ? (
            <Button
              type="button"
              variant="danger"
              size="sm"
              className="tg-composer-btn"
              onClick={onStop}
              aria-label="Stop response"
            >
              <StopIcon />
              <span>Stop</span>
            </Button>
          ) : (
            <Button
              type="submit"
              variant="primary"
              size="sm"
              className="tg-composer-btn"
              disabled={!canSend}
              aria-label="Send message"
            >
              <ArrowUpIcon />
              <span>Send</span>
            </Button>
          )}
        </div>
      </div>

      <div className="tg-genie-composer-meta">
        <span id={hintId} className="tg-hint">
          <span className="tg-desk-shortcut">Enter to send · Shift+Enter for new line · </span>
          Typing &ldquo;yes&rdquo; never approves an order.
        </span>
        {showCounter && (
          <span
            className={`tg-hint num ${overLimit ? "tg-field-error" : ""}`.trim()}
            aria-live="polite"
          >
            {trimmedLength}/{MAX_CHAT_MESSAGE_CHARS}
          </span>
        )}
      </div>
    </form>
  );
}
