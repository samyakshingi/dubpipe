import { useCallback, useEffect, useState } from "react";
import { Navigate, Route, Routes, useNavigate } from "react-router";
import { api, setUnauthorizedHandler } from "./api/client";
import { EventStreamProvider } from "./api/useEventStream";
import { AppShell } from "./components/AppShell";
import { ToastProvider } from "./components/ToastStack";
import { AnalyticsPage } from "./pages/AnalyticsPage";
import { JobDetailPage } from "./pages/JobDetailPage";
import { KeysPage } from "./pages/KeysPage";
import { LoginPage } from "./pages/LoginPage";
import { QueuePage } from "./pages/QueuePage";
import { SettingsPage } from "./pages/SettingsPage";

export function AppContent() {
  const navigate = useNavigate();
  const [authState, setAuthState] = useState<
    "checking" | "authenticated" | "unauthenticated"
  >("checking");

  useEffect(() => {
    setUnauthorizedHandler(() => {
      setAuthState("unauthenticated");
      navigate("/login", { replace: true });
    });
    return () => setUnauthorizedHandler(null);
  }, [navigate]);

  useEffect(() => {
    let active = true;
    api
      .authMe()
      .then((res) => {
        if (!active) return;
        setAuthState(res.authenticated ? "authenticated" : "unauthenticated");
      })
      .catch(() => {
        if (!active) return;
        setAuthState("unauthenticated");
      });
    return () => {
      active = false;
    };
  }, []);

  const handleLogout = useCallback(async () => {
    try {
      await api.logout();
    } catch {
      // Clear local gate regardless
    }
    setAuthState("unauthenticated");
    navigate("/login", { replace: true });
  }, [navigate]);

  if (authState === "checking") {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[#0B0D10] text-sm text-zinc-400">
        Loading FlowRelay Studio...
      </div>
    );
  }

  return (
    <EventStreamProvider enabled={authState === "authenticated"}>
      <Routes>
        <Route
          path="/login"
          element={
            authState === "authenticated" ? (
              <Navigate to="/" replace />
            ) : (
              <LoginPage
                onAuthenticated={() => {
                  setAuthState("authenticated");
                  navigate("/", { replace: true });
                }}
              />
            )
          }
        />
        <Route
          path="/*"
          element={
            authState !== "authenticated" ? (
              <Navigate to="/login" replace />
            ) : (
              <AppShell onLogout={handleLogout}>
                <Routes>
                  <Route path="/" element={<QueuePage />} />
                  <Route path="/jobs/:jobId" element={<JobDetailPage />} />
                  <Route path="/keys" element={<KeysPage />} />
                  <Route path="/analytics" element={<AnalyticsPage />} />
                  <Route
                    path="/settings"
                    element={<SettingsPage onLogout={handleLogout} />}
                  />
                  <Route path="*" element={<Navigate to="/" replace />} />
                </Routes>
              </AppShell>
            )
          }
        />
      </Routes>
    </EventStreamProvider>
  );
}

export default function App() {
  return (
    <ToastProvider>
      <AppContent />
    </ToastProvider>
  );
}
