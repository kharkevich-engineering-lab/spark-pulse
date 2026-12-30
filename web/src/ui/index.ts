/** The primitives layer.
 *
 * One file per control, each replacing every copy that was in the tree. A page
 * imports from `@/ui`; nothing under `@/ui` imports from a page.
 */

export { Button, IconButton } from "./Button";
export type { ButtonProps, ButtonSize, ButtonVariant, IconButtonProps } from "./Button";

export { Card } from "./Card";
export type { CardProps } from "./Card";

export { Code } from "./Code";
export type { CodeProps } from "./Code";

export { EmptyState } from "./EmptyState";
export type { EmptyStateProps } from "./EmptyState";

export { ErrorLine } from "./ErrorLine";
export type { ErrorLineProps } from "./ErrorLine";

export { Field, Input, Segmented, Select, Textarea } from "./Field";
export type { FieldProps, InputProps, SegmentedProps, SelectProps, TextareaProps } from "./Field";

export { Modal, ConfirmModal, AlertModal } from "./Modal";
export type { ModalProps, ModalSize, ConfirmModalProps, AlertModalProps, AlertTone } from "./Modal";

export { NodeScopedDialog } from "./NodeScopedDialog";
export type { NodeScopedDialogProps, NodePresenceLike, NodeScopeVerb } from "./NodeScopedDialog";

export { NodeState } from "./NodeState";
export type { NodeCondition, NodeStateProps } from "./NodeState";

export { READING, Stat, StatStrip } from "./StatStrip";
export type { StatProps } from "./StatStrip";

export { Pager } from "./Pager";
export type { PagerProps } from "./Pager";
export { PageHeader } from "./PageHeader";
export type { PageHeaderProps } from "./PageHeader";

export {
  ProgressRow,
  ACTIVE_STATES,
  isActive,
  progressPercent,
  transferred,
} from "./ProgressRow";
export type { ProgressJob, ProgressRowProps } from "./ProgressRow";

export { Fold } from "./Fold";
export type { FoldProps } from "./Fold";
export { Skeleton, SkeletonBlock } from "./Skeleton";
export type { SkeletonProps } from "./Skeleton";

export { Spinner } from "./Spinner";
export type { SpinnerProps } from "./Spinner";

export { StatusBadge, isSettling, statusTone, TONE_TEXT } from "./StatusBadge";
export type { StatusBadgeProps, StatusTone } from "./StatusBadge";

export { Tabs, tabTips } from "./Tabs";
export type { TabItem, TabsProps } from "./Tabs";

export { Toggle } from "./Toggle";
export type { ToggleProps } from "./Toggle";

export { Section } from "./Section";
export type { SectionProps } from "./Section";

export { Table, THead, Th, Tr, Td, EmptyRow, DetailRow } from "./DataTable";
export type { ThProps, TrProps, TdProps } from "./DataTable";

export { Toolbar, SearchInput, matchesQuery } from "./Toolbar";
export type { SearchInputProps } from "./Toolbar";

export { KeyValues } from "./KeyValues";

export { InfoTip } from "./InfoTip";
export type { InfoTipProps } from "./InfoTip";
export { DetailHeader, type DetailHeaderProps } from "./DetailHeader";
export { ShellHeaderContext, useShellHeader, type ShellHeaderSlot } from "./ShellHeader";

export { useSort, sortRows, nextSort } from "./sort";
export type { SortDir, SortState, SortValue, SortProps } from "./sort";
export { Tip, useTip, TIP_DELAY_MS } from "./Tooltip";
export type { TipHandle } from "./Tooltip";
