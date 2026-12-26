import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { describe, expect, it, vi } from "vitest";
import { AppContent } from "../App";
import { ToastProvider } from "../components/ToastStack";

function jsonResp(body: unknown, status = 200, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

function renderApp(initialPath = "/") {
  return render(
    <MemoryRouter initialEntries={[initialPath]}>
      <ToastProvider>
        <AppContent />
      </ToastProvider>
    </MemoryRouter>
  );
}

describe("Login and Auth gate", () => {
  it("shows 429 lockout countdown when rate limited", async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === "/api/auth/me") return jsonResp({ detail: "Unauth" }, 401);
        if (url === "/api/auth/login") {
          return jsonResp(
            { detail: "Too many failed login attempts." },
            429,
            { "Retry-After": "95" }
          );
        }
        return jsonResp({}, 404);
      })
    );

    renderApp("/login");
    const input = await screen.findByPlaceholderText("Password / PIN");
    await user.type(input, "wrong");
    await user.click(screen.getByRole("button", { name: "Sign In" }));

    expect(
      await screen.findByText(/Too many attempts\. Try again in 01:35\./i)
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Sign In" })).toBeDisabled();
  });

  it("shows set_ui_password setup command on 503", async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === "/api/auth/me") return jsonResp({ detail: "Unauth" }, 401);
        if (url === "/api/auth/login") {
          return jsonResp({ detail: "Not configured" }, 503);
        }
        return jsonResp({}, 404);
      })
    );

    renderApp("/login");
    const input = await screen.findByPlaceholderText("Password / PIN");
    await user.type(input, "pass");
    await user.click(screen.getByRole("button", { name: "Sign In" }));

    expect(
      await screen.findByText(/flowrelay\.scripts\.set_ui_password/i)
    ).toBeInTheDocument();
  });

  it("redirects authenticated user from /login to Queue /", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === "/api/auth/me") {
          return jsonResp({
            authenticated: true,
            expires_at: "2026-12-30T00:00:00Z",
            ist_now: "2026-12-25T20:00:00+05:30",
          });
        }
        if (url.startsWith("/api/jobs")) {
          return jsonResp({
            items: [],
            total: 0,
            limit: 50,
            offset: 0,
            status_counts: {},
            queue: { inflight_job_ids: [], queued_count: 0, max_concurrent: 1 },
          });
        }
        if (url === "/api/brands") return jsonResp({ items: [] });
        if (url === "/api/presets/voices") {
          return jsonResp({ version: 1, voices: {}, genre_defaults: {} });
        }
        return jsonResp({}, 404);
      })
    );

    renderApp("/login");
    await waitFor(() => {
      expect(screen.getByText("Pipeline Queue")).toBeInTheDocument();
    });
  });
});
