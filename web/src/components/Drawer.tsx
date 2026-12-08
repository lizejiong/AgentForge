import { useEffect, useId, type ReactNode } from "react";
import { IconClose } from "./Icons";

interface DrawerProps {
  open: boolean;
  title: string;
  subtitle?: string;
  size?: "md" | "lg";
  headerExtra?: ReactNode;
  footer?: ReactNode;
  onClose: () => void;
  children: ReactNode;
}

export function Drawer({
  open,
  title,
  subtitle,
  size = "lg",
  headerExtra,
  footer,
  onClose,
  children,
}: DrawerProps) {
  const titleId = useId();

  useEffect(() => {
    if (!open) return;
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      document.body.style.overflow = prevOverflow;
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [open, onClose]);

  if (!open) return null;

  return (
    <div
      className="drawer-backdrop"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        className={`drawer-panel drawer-${size}`}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
      >
        <header className="drawer-header">
          <div className="drawer-header-text">
            <h2 id={titleId}>{title}</h2>
            {subtitle && <p className="field-hint">{subtitle}</p>}
          </div>
          <div className="drawer-header-actions">
            {headerExtra}
            <button
              type="button"
              className="ghost icon-btn"
              aria-label="关闭抽屉"
              onClick={onClose}
            >
              <IconClose size={16} />
            </button>
          </div>
        </header>
        <div className="drawer-body">{children}</div>
        {footer && <footer className="drawer-footer">{footer}</footer>}
      </div>
    </div>
  );
}
