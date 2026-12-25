import {
  useState,
  type InputHTMLAttributes,
  type ReactNode,
  type SelectHTMLAttributes,
  type TextareaHTMLAttributes,
} from "react";

interface BaseFieldProps {
  id: string;
  label: string;
  hint?: string;
  error?: string;
}

export interface InputFieldProps extends Omit<InputHTMLAttributes<HTMLInputElement>, "id" | "prefix">, BaseFieldProps {
  passwordToggle?: boolean;
  leadingIcon?: ReactNode;
  prefix?: string;
}

export function InputField({
  id,
  label,
  hint,
  error,
  passwordToggle = false,
  leadingIcon,
  prefix,
  type = "text",
  className = "",
  ...rest
}: InputFieldProps) {
  const [revealed, setRevealed] = useState(false);
  const hintId = hint ? `${id}-hint` : undefined;
  const errId = error ? `${id}-error` : undefined;
  const describedBy = [hintId, errId].filter(Boolean).join(" ") || undefined;
  const effectiveType = passwordToggle ? (revealed ? "text" : "password") : type;
  const hasLeading = Boolean(leadingIcon || prefix);

  const inputClasses = [
    "tg-input",
    hasLeading ? "has-leading" : "",
    passwordToggle ? "has-toggle" : "",
    className,
  ]
    .filter(Boolean)
    .join(" ");

  const inputEl = (
    <input
      id={id}
      type={effectiveType}
      className={inputClasses}
      aria-invalid={error ? true : undefined}
      aria-describedby={describedBy}
      {...rest}
    />
  );

  const wrappedInput =
    passwordToggle || hasLeading ? (
      <div className="tg-input-wrap">
        {leadingIcon && (
          <span className="tg-input-leading" aria-hidden="true">
            {leadingIcon}
          </span>
        )}
        {!leadingIcon && prefix && (
          <span className="tg-input-leading tg-input-prefix" aria-hidden="true">
            {prefix}
          </span>
        )}
        {inputEl}
        {passwordToggle && (
          <button
            type="button"
            className="tg-pw-toggle"
            aria-pressed={revealed}
            aria-label={revealed ? "Hide password" : "Show password"}
            onClick={() => setRevealed((prev) => !prev)}
          >
            {revealed ? "Hide" : "Show"}
          </button>
        )}
      </div>
    ) : (
      inputEl
    );

  return (
    <div className="tg-field">
      <label htmlFor={id} className="tg-label">
        {label}
      </label>
      {hint && (
        <span id={hintId} className="tg-hint">
          {hint}
        </span>
      )}
      {wrappedInput}
      {error && (
        <span id={errId} className="tg-field-error" role="alert">
          {error}
        </span>
      )}
    </div>
  );
}

export interface TextareaFieldProps extends Omit<TextareaHTMLAttributes<HTMLTextAreaElement>, "id">, BaseFieldProps {}

export function TextareaField({
  id,
  label,
  hint,
  error,
  className = "",
  ...rest
}: TextareaFieldProps) {
  const hintId = hint ? `${id}-hint` : undefined;
  const errId = error ? `${id}-error` : undefined;
  const describedBy = [hintId, errId].filter(Boolean).join(" ") || undefined;

  return (
    <div className="tg-field">
      <label htmlFor={id} className="tg-label">
        {label}
      </label>
      {hint && (
        <span id={hintId} className="tg-hint">
          {hint}
        </span>
      )}
      <textarea
        id={id}
        className={`tg-textarea ${className}`.trim()}
        aria-invalid={error ? true : undefined}
        aria-describedby={describedBy}
        {...rest}
      />
      {error && (
        <span id={errId} className="tg-field-error" role="alert">
          {error}
        </span>
      )}
    </div>
  );
}

export interface SelectFieldProps extends Omit<SelectHTMLAttributes<HTMLSelectElement>, "id">, BaseFieldProps {
  children: ReactNode;
}

export function SelectField({
  id,
  label,
  hint,
  error,
  className = "",
  children,
  ...rest
}: SelectFieldProps) {
  const hintId = hint ? `${id}-hint` : undefined;
  const errId = error ? `${id}-error` : undefined;
  const describedBy = [hintId, errId].filter(Boolean).join(" ") || undefined;

  return (
    <div className="tg-field">
      <label htmlFor={id} className="tg-label">
        {label}
      </label>
      {hint && (
        <span id={hintId} className="tg-hint">
          {hint}
        </span>
      )}
      <select
        id={id}
        className={`tg-select ${className}`.trim()}
        aria-invalid={error ? true : undefined}
        aria-describedby={describedBy}
        {...rest}
      >
        {children}
      </select>
      {error && (
        <span id={errId} className="tg-field-error" role="alert">
          {error}
        </span>
      )}
    </div>
  );
}

export interface CheckboxPillProps extends Omit<InputHTMLAttributes<HTMLInputElement>, "type"> {
  id: string;
  label: string;
}

export function CheckboxPill({ id, label, ...rest }: CheckboxPillProps) {
  return (
    <div className="tg-check-pill">
      <input id={id} type="checkbox" {...rest} />
      <label htmlFor={id} style={{ cursor: "pointer" }}>
        {label}
      </label>
    </div>
  );
}
