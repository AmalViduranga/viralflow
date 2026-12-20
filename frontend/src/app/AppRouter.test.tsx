import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { beforeEach, describe, expect, it } from "vitest";

import { AppRoutes } from "@/app/AppRouter";
import { ROUTES } from "@/app/routes";
import { ThemeProvider } from "@/app/ThemeProvider";
import { SIDEBAR_STORAGE_KEY } from "@/lib/sidebar";

function renderAtRoute(initialPath: string) {
  return render(
    <ThemeProvider>
      <MemoryRouter initialEntries={[initialPath]}>
        <AppRoutes />
      </MemoryRouter>
    </ThemeProvider>,
  );
}

describe("Application routing, responsive shell, and accessible navigation", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  it("renders all admin routes with active aria-current navigation indicators", async () => {
    const user = userEvent.setup();
    renderAtRoute(ROUTES.OVERVIEW);

    const mainNav = screen.getByRole("navigation", { name: "Main navigation" });
    expect(within(mainNav).getByRole("link", { name: "Overview" })).toHaveAttribute(
      "aria-current",
      "page",
    );

    await user.click(within(mainNav).getByRole("link", { name: "Channels" }));
    expect(screen.getByRole("heading", { level: 1, name: "Channels" })).toBeInTheDocument();
    expect(within(mainNav).getByRole("link", { name: "Channels" })).toHaveAttribute(
      "aria-current",
      "page",
    );

    await user.click(within(mainNav).getByRole("link", { name: "Sessions" }));
    expect(screen.getByRole("heading", { level: 1, name: "Sessions" })).toBeInTheDocument();
    expect(within(mainNav).getByRole("link", { name: "Sessions" })).toHaveAttribute(
      "aria-current",
      "page",
    );

    await user.click(within(mainNav).getByRole("link", { name: "Settings" }));
    expect(screen.getByRole("heading", { level: 1, name: "Settings" })).toBeInTheDocument();
    expect(within(mainNav).getByRole("link", { name: "Settings" })).toHaveAttribute(
      "aria-current",
      "page",
    );
  });

  it("renders /login outside the admin shell and renders NotFoundPage for unknown routes", () => {
    const { unmount } = renderAtRoute(ROUTES.LOGIN);
    expect(
      screen.getByRole("heading", { level: 1, name: "Sign in to ViralFlow" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("complementary", { name: "Primary sidebar" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("navigation", { name: "Mobile navigation" })).not.toBeInTheDocument();
    unmount();

    renderAtRoute("/does-not-exist");
    expect(screen.getByRole("heading", { name: "Page not found" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Back to overview" })).toHaveAttribute(
      "href",
      ROUTES.OVERVIEW,
    );
  });

  it("collapses and expands the desktop sidebar and persists non-sensitive preference", async () => {
    const user = userEvent.setup();
    renderAtRoute(ROUTES.OVERVIEW);

    const sidebar = screen.getByRole("complementary", { name: "Primary sidebar" });
    expect(sidebar).toHaveAttribute("data-collapsed", "false");

    const collapseBtn = screen.getByRole("button", { name: "Collapse sidebar" });
    expect(collapseBtn).toHaveAttribute("aria-expanded", "true");
    await user.click(collapseBtn);

    expect(sidebar).toHaveAttribute("data-collapsed", "true");
    expect(window.localStorage.getItem(SIDEBAR_STORAGE_KEY)).toBe("true");

    const expandBtn = screen.getByRole("button", { name: "Expand sidebar" });
    expect(expandBtn).toHaveAttribute("aria-expanded", "false");
    await user.click(expandBtn);

    expect(sidebar).toHaveAttribute("data-collapsed", "false");
    expect(window.localStorage.getItem(SIDEBAR_STORAGE_KEY)).toBe("false");
  });

  it("opens mobile More menu dialog, closes on Escape restoring focus, and navigates to Settings", async () => {
    const user = userEvent.setup();
    renderAtRoute(ROUTES.OVERVIEW);

    const moreButton = screen.getByRole("button", { name: "More navigation options" });
    await user.click(moreButton);

    const dialog = screen.getByRole("dialog", { name: "More destinations" });
    expect(dialog).toBeInTheDocument();

    // Pressing Escape closes the dialog and restores focus to the trigger button.
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: "More destinations" })).not.toBeInTheDocument();
    expect(moreButton).toHaveFocus();

    // Reopen and navigate to Settings via secondary navigation.
    await user.click(moreButton);
    const secondaryNav = screen.getByRole("navigation", { name: "Secondary navigation" });
    await user.click(within(secondaryNav).getByRole("link", { name: "Settings" }));
    expect(screen.getByRole("heading", { level: 1, name: "Settings" })).toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: "More destinations" })).not.toBeInTheDocument();
  });

  it("handles keyboard Escape and focus restoration for ChannelSelector and AccountMenu", async () => {
    const user = userEvent.setup();
    renderAtRoute(ROUTES.OVERVIEW);

    const channelBtn = screen.getByRole("button", { name: /No channels/i });
    await user.click(channelBtn);
    expect(screen.getByRole("menu", { name: "Channel selector" })).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("menu", { name: "Channel selector" })).not.toBeInTheDocument();
    expect(channelBtn).toHaveFocus();

    const accountBtn = screen.getByRole("button", { name: "Account menu" });
    await user.click(accountBtn);
    expect(screen.getByRole("menu", { name: "Administrator account menu" })).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(
      screen.queryByRole("menu", { name: "Administrator account menu" }),
    ).not.toBeInTheDocument();
    expect(accountBtn).toHaveFocus();
  });
});
