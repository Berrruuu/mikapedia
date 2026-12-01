import { createFileRoute } from "@tanstack/react-router";
import { MT5MonitoringPage } from "@/components/mt5-monitoring-page";

export const Route = createFileRoute("/admin/mt5/real")({
  component: () => <MT5MonitoringPage accountType="real" />,
});
