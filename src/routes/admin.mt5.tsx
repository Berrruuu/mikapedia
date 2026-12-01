import { createFileRoute, Outlet } from "@tanstack/react-router";

function MT5Layout() {
  return <Outlet />;
}

export const Route = createFileRoute("/admin/mt5")({
  component: MT5Layout,
});
