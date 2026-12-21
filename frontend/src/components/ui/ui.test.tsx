import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { StrictMode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ThemeProvider } from "@/app/ThemeProvider";
import {
  Alert,
  Badge,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardFooter,
  CardHeader,
  CardTitle,
  Input,
  Logo,
  Skeleton,
  ThemeToggle,
} from "@/components/ui";
import { THEME_STORAGE_KEY } from "@/lib/theme";

describe("UI component primitives and accessibility", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  it("renders the exact approved 3-path ViralFlow Logo mark and wordmark variants", () => {
    const { container, rerender } = render(<Logo variant="mark" size="lg" />);
    const mark = screen.getByRole("img", { name: "ViralFlow" });
    expect(mark).toBeInTheDocument();

    const paths = container.querySelectorAll("svg[viewBox='0 0 40 40'] path");
    expect(paths).toHaveLength(3);
    expect(paths[0]?.getAttribute("fill")).toBe("#b493ff");
    expect(paths[0]?.getAttribute("d")).toBe("M1 5h10l10 20-5 10z");
    expect(paths[1]?.getAttribute("fill")).toBe("#8552ff");
    expect(paths[1]?.getAttribute("d")).toBe("M16 35 30 5h9L25 35z");
    expect(paths[2]?.getAttribute("fill")).toBe("#b899ff");
    expect(paths[2]?.getAttribute("d")).toBe("m16 5 10 5-6 5z");

    rerender(<Logo variant="wordmark" size="md" />);
    expect(screen.getByText("ViralFlow")).toBeInTheDocument();
  });

  it("renders Button variants and supports keyboard activation", async () => {
    const user = userEvent.setup();
    const onClick = vi.fn();

    render(
      <div>
        <Button variant="primary" onClick={onClick}>
          Save
        </Button>
        <Button variant="destructive" disabled>
          Disabled
        </Button>
      </div>,
    );

    const saveBtn = screen.getByRole("button", { name: "Save" });
    expect(saveBtn).toHaveAttribute("type", "button");
    saveBtn.focus();
    await user.keyboard("{Enter}");
    await user.keyboard(" ");
    expect(onClick).toHaveBeenCalledTimes(2);

    expect(screen.getByRole("button", { name: "Disabled" })).toBeDisabled();
  });

  it("links Input labels, hints, and error messages with aria attributes", () => {
    const { rerender } = render(
      <Input label="Channel Slug" hint="Lowercase letters only." placeholder="twistloop" />,
    );
    const input = screen.getByLabelText("Channel Slug");
    expect(input).not.toHaveAttribute("aria-invalid");
    expect(input).toHaveAccessibleDescription("Lowercase letters only.");

    rerender(<Input label="Channel Slug" error="Slug is required." />);
    const errorInput = screen.getByLabelText("Channel Slug");
    expect(errorInput).toHaveAttribute("aria-invalid", "true");
    expect(errorInput).toHaveAccessibleDescription("Slug is required.");
    expect(screen.getByRole("alert")).toHaveTextContent("Slug is required.");
  });

  it("renders Card, Badge, Alert semantic roles, and decorative Skeleton", () => {
    const { container } = render(
      <Card>
        <CardHeader>
          <CardTitle>System Panel</CardTitle>
          <CardDescription>Foundation status</CardDescription>
        </CardHeader>
        <CardContent>
          <Badge variant="accent">Electric Violet</Badge>
          <Alert variant="info" title="Notice">
            Informational message
          </Alert>
          <Alert variant="error" title="Error">
            Failure message
          </Alert>
          <Skeleton className="h-4 w-24" />
        </CardContent>
        <CardFooter>Footer</CardFooter>
      </Card>,
    );

    expect(screen.getByRole("heading", { name: "System Panel" })).toBeInTheDocument();
    expect(screen.getByText("Electric Violet")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Informational message");
    expect(screen.getByRole("alert")).toHaveTextContent("Failure message");
    expect(container.querySelector("[aria-hidden='true'].h-4.w-24")).not.toBeNull();
  });

  it("toggles dark and light themes under StrictMode with dynamic action label (no aria-pressed)", async () => {
    const user = userEvent.setup();

    render(
      <StrictMode>
        <ThemeProvider>
          <ThemeToggle showLabel />
        </ThemeProvider>
      </StrictMode>,
    );

    const toggle = screen.getByRole("button", { name: "Switch to light theme" });
    expect(toggle).not.toHaveAttribute("aria-pressed");
    expect(document.documentElement.getAttribute("data-theme")).toBe("dark");
    // Initial mount must not write localStorage before user changes theme.
    expect(window.localStorage.length).toBe(0);

    await user.click(toggle);
    const darkToggle = screen.getByRole("button", { name: "Switch to dark theme" });
    expect(darkToggle).not.toHaveAttribute("aria-pressed");
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
    expect(window.localStorage.getItem(THEME_STORAGE_KEY)).toBe("light");
    expect(window.localStorage.length).toBe(1);

    // Keyboard activation toggles cleanly back to dark even under StrictMode.
    darkToggle.focus();
    await user.keyboard("{Enter}");
    expect(screen.getByRole("button", { name: "Switch to light theme" })).toBeInTheDocument();
    expect(document.documentElement.getAttribute("data-theme")).toBe("dark");
    expect(window.localStorage.getItem(THEME_STORAGE_KEY)).toBe("dark");
  });
});
