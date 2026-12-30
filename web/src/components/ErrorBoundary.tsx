import React, { Component, ErrorInfo, ReactNode } from "react";
import { translate, useT } from "@/lib/i18n";
import { AlertCircle, RefreshCw } from "lucide-react";
import { Button } from "@/ui";

interface ErrorBoundaryProps {
  children: ReactNode;
  fallback?: ReactNode;
  onError?: (error: Error, errorInfo: ErrorInfo) => void;
}

interface ErrorBoundaryState {
  hasError: boolean;
  error: Error | null;
}

export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  constructor(props: ErrorBoundaryProps) {
    super(props);
    this.state = { hasError: false, error: null };
  }

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { hasError: true, error };
  }

  componentDidCatch(error: Error, errorInfo: ErrorInfo): void {
    console.error("ErrorBoundary caught an error:", error, errorInfo);
    this.props.onError?.(error, errorInfo);
  }

  resetErrorBoundary = (): void => {
    this.setState({ hasError: false, error: null });
  };

  render(): ReactNode {
    if (this.state.hasError) {
      if (this.props.fallback) {
        return this.props.fallback;
      }

      return (
        <div className="min-h-[400px] flex items-center justify-center p-8">
          <div className="text-center max-w-md">
            <AlertCircle size={48} className="mx-auto mb-4 text-danger" />
            <h2 className="text-xl font-bold mb-2">{translate("en", "errorBoundary.heading")}</h2>
            <p className="text-text-muted mb-4">
              {this.state.error?.message || translate("en", "errorBoundary.unexpected")}
            </p>
            <Button tip={translate("en", "tips.errorBoundary.tryAgain")} variant="primary" icon={RefreshCw} onClick={this.resetErrorBoundary}>
              {translate("en", "errorBoundary.tryAgain")}
            </Button>
          </div>
        </div>
      );
    }

    return this.props.children;
  }
}

// ── Default Fallback UI ──────────────────────────────────────────────────────

export const DefaultErrorFallback: React.FC = () => {
  const t = useT();
  return (
  <div className="min-h-[400px] flex items-center justify-center p-8">
    <div className="text-center max-w-md">
      <AlertCircle size={48} className="mx-auto mb-4 text-danger" />
      <h2 className="text-xl font-bold mb-2">{t("errorBoundary.heading")}</h2>
      <p className="text-text-muted mb-4">{t("errorBoundary.pageBody")}</p>
      <Button tip={null} variant="primary" icon={RefreshCw} onClick={() => window.location.reload()}>
        {t("errorBoundary.reload")}
      </Button>
    </div>
  </div>
  );
};
