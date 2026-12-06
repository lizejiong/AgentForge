import { useState } from "react";
import { IconCheck, IconCopy } from "./Icons";

interface Props {
  text: string;
  label?: string;
  display?: string;
  className?: string;
  title?: string;
}

export function CopyChip({ text, label, display, className = "", title }: Props) {
  const [copied, setCopied] = useState(false);

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    } catch {
      // Clipboard API may be unavailable in restricted contexts.
    }
  };

  return (
    <button
      type="button"
      className={`copy-chip ${copied ? "copied" : ""} ${className}`.trim()}
      onClick={copy}
      title={copied ? "已复制" : title ?? `点击复制 ${text}`}
      aria-label={label ?? `复制 ${text}`}
    >
      <code>{display ?? text}</code>
      {copied ? <IconCheck size={12} /> : <IconCopy size={12} />}
    </button>
  );
}
