/** Generic slide-in drawer component.

Usage:
```tsx
<SlideDrawer open={open} onClose={onClose}
  header={
    <div>
      <h3 className="text-xl font-bold">{title}</h3>
      <p className="text-sm text-text-muted">{subtitle}</p>
    </div>
  }
  actions={
    <>
      <Button>Save</Button>
      <Button onClick={onClose}>✕</Button>
    </>
  }>
  <div className="px-6 py-5">{children}</div>
</SlideDrawer>
```
*/

import { useCallback, useEffect, useRef } from "react";

interface SlideDrawerProps {
  open: boolean;
  onClose: () => void;
  header: React.ReactNode;
  actions: React.ReactNode;
  /** What the drawer's subject can have done to it, pinned to the bottom so
   *  the actions stay put while the details scroll. */
  footer?: React.ReactNode;
  children: React.ReactNode;
}

export default function SlideDrawer({ open, onClose, header, actions, footer, children }: SlideDrawerProps) {
  const drawerRef = useRef<HTMLDivElement>(null);

  const handleKeyDown = useCallback(() => {
    // Don't close the drawer if a nested confirm modal is handling Escape
    if (document.querySelector("[data-confirm-modal]")) return;
    onClose();
  }, [onClose]);

  useEffect(() => {
    if (!open) return;
    drawerRef.current?.focus();
    const handler = (e: KeyboardEvent) => {
      if (e.key === "Escape") handleKeyDown();
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [open, handleKeyDown]);

  if (!open) return null;

  return (
    // eslint-disable-next-line jsx-a11y/click-events-have-key-events,jsx-a11y/no-static-element-interactions -- the backdrop is not a control; Escape closes the drawer
    <div className="fixed inset-0 z-50 flex justify-end" onClick={onClose}>
      {/* eslint-disable-next-line jsx-a11y/click-events-have-key-events,jsx-a11y/no-static-element-interactions -- the backdrop is not a control; Escape closes the drawer */}
      <div
        ref={drawerRef}
        tabIndex={-1}
        className="h-full w-full max-w-2xl bg-surface border-l border-border flex flex-col overflow-hidden outline-none"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header row: content + actions */}
        <div className="sticky top-0 bg-surface border-b border-border px-6 py-4 flex items-start justify-between gap-3 shrink-0">
          <div className="flex-1 min-w-0">
            {header}
          </div>
          <div className="flex items-center gap-2 shrink-0">
            {actions}
          </div>
        </div>

        {/* Content */}
        <div className="flex-1 overflow-y-auto">
          {children}
        </div>

        {footer && (
          <div
            data-testid="drawer-footer"
            className="shrink-0 border-t border-border bg-surface px-6 pt-3 pb-[calc(0.75rem+env(safe-area-inset-bottom,0px))] flex flex-wrap items-center gap-2"
          >
            {footer}
          </div>
        )}
      </div>
    </div>
  );
}
