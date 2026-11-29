"use client";

import {
  AlertTriangle,
  ClipboardCheck,
  Eye,
  FileText,
  LayoutDashboard,
  LogIn,
  LogOut,
  Menu,
  Moon,
  Send,
  Sun,
  Users,
  Workflow,
  X,
} from "lucide-react";
import { useTheme } from "next-themes";
import { useLocale, useTranslations } from "next-intl";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useState, type ReactNode } from "react";

import { useAuth } from "@/components/auth-provider";
import { cn } from "@/lib/utils";

/**
 * The screens this organisation works in, in the order the work flows.
 *
 * `segment` is the locale-independent path segment; the rendered `href` prefixes the
 * current locale, because a link that dropped it would silently switch the reader's
 * language. `labelKey` points into the shared catalogue rather than carrying English
 * here, so the sidebar translates with the rest of the page.
 */
const NAV = [
  { segment: "/dashboard", labelKey: "nav.dashboard", icon: LayoutDashboard },
  { segment: "/contracts", labelKey: "nav.contracts", icon: FileText },
  { segment: "/review", labelKey: "nav.review", icon: ClipboardCheck },
  { segment: "/agent", labelKey: "nav.agent", icon: Workflow },
  { segment: "/escalations", labelKey: "nav.escalations", icon: AlertTriangle },
  { segment: "/notifications", labelKey: "nav.notifications", icon: Send },
  { segment: "/attention", labelKey: "nav.attention", icon: Eye },
  { segment: "/users", labelKey: "nav.users", icon: Users },
] as const;

/**
 * The persistent chrome around every screen.
 *
 * The app shipped each page as a standalone document — its own `<main>`, its own
 * `max-width`, no navigation — so the only way to reach a screen was to type its
 * URL, and consecutive pages looked like separate products. The Phase 0 demo solved
 * this with a sidebar-and-header shell, and this is that shell ported to the real
 * app: same tokens, same active-state rule, same mobile drawer.
 *
 * Three deliberate differences from the demo's:
 *
 * * **Links carry the locale.** The demo is English-only, so `/dashboard` was a
 *   complete URL. Here the locale is a path segment, so every `href` is built from
 *   the active locale.
 * * **No "Mocked" marker.** Everything on these screens is read from the API. A
 *   demo badge would be a false claim in the opposite direction.
 * * **The identity is the real session.** The demo printed a hard-coded
 *   `admin@acme.test`; this reads `useAuth()`, so a signed-out visitor gets a sign-in
 *   link instead of a fabricated account.
 */
export function AppShell({ children }: { children: ReactNode }) {
  const t = useTranslations();
  const locale = useLocale();
  const pathname = usePathname();
  const { user, signOut } = useAuth();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);

  // Close the mobile drawer whenever the route changes; otherwise it stays over the
  // screen the reader just navigated to.
  useEffect(() => {
    setOpen(false);
  }, [pathname]);

  const href = (segment: string) => `/${locale}${segment}`;
  const active = (segment: string) =>
    pathname === href(segment) || pathname.startsWith(`${href(segment)}/`);

  async function endSession() {
    setBusy(true);
    try {
      await signOut();
    } catch {
      // A sign-out that fails has already cleared the local session; saying so here
      // would put a transport message in the chrome of every screen.
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex min-h-screen">
      {open ? (
        <div
          className="fixed inset-0 z-30 bg-black/40 lg:hidden"
          onClick={() => setOpen(false)}
          aria-hidden
        />
      ) : null}

      <aside
        className={cn(
          "fixed inset-y-0 left-0 z-40 flex w-60 flex-col border-r bg-card transition-transform",
          "lg:static lg:translate-x-0",
          open ? "translate-x-0" : "-translate-x-full",
        )}
        aria-label={t("shell.navigation")}
      >
        <div className="flex h-14 items-center gap-2 border-b border-border px-4">
          <Workflow className="h-5 w-5 text-primary" aria-hidden />
          <Link href={href("")} className="text-sm font-semibold tracking-tight">
            {t("app.name")}
          </Link>
          <button
            type="button"
            className="ml-auto rounded p-1 hover:bg-muted lg:hidden"
            onClick={() => setOpen(false)}
            aria-label={t("shell.closeNavigation")}
          >
            <X className="h-4 w-4" aria-hidden />
          </button>
        </div>

        <nav className="flex-1 space-y-1 overflow-y-auto p-3">
          {NAV.map((item) => {
            const Icon = item.icon;
            const current = active(item.segment);
            return (
              <Link
                key={item.segment}
                href={href(item.segment)}
                aria-current={current ? "page" : undefined}
                className={cn(
                  "flex items-center gap-2 rounded-md px-3 py-2 text-sm transition-colors",
                  current
                    ? "bg-accent font-medium text-accent-foreground"
                    : "text-muted-foreground hover:bg-muted hover:text-foreground",
                )}
              >
                <Icon className="h-4 w-4" aria-hidden />
                {t(item.labelKey)}
              </Link>
            );
          })}
        </nav>

        <div className="space-y-2 border-t border-border p-3">
          {user === null ? (
            <Link
              href={href("/login")}
              className="flex items-center gap-2 rounded-md px-3 py-2 text-sm text-muted-foreground hover:bg-muted hover:text-foreground"
            >
              <LogIn className="h-4 w-4" aria-hidden />
              {t("home.signIn")}
            </Link>
          ) : (
            <>
              <p className="truncate px-1 text-[11px] text-muted-foreground" title={user.email}>
                {user.email}
              </p>
              <button
                type="button"
                disabled={busy}
                onClick={() => {
                  void endSession();
                }}
                className="flex w-full items-center gap-2 rounded-md px-3 py-2 text-sm text-muted-foreground hover:bg-muted hover:text-foreground disabled:opacity-50"
              >
                <LogOut className="h-4 w-4" aria-hidden />
                {t("home.signOut")}
              </button>
            </>
          )}
        </div>
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-20 flex h-14 items-center gap-2 border-b border-border bg-background/90 px-3 backdrop-blur sm:px-4">
          <button
            type="button"
            className="rounded p-1.5 hover:bg-muted lg:hidden"
            onClick={() => setOpen(true)}
            aria-label={t("shell.openNavigation")}
          >
            <Menu className="h-5 w-5" aria-hidden />
          </button>

          <div className="ml-auto flex items-center gap-1.5">
            <ThemeToggle />
          </div>
        </header>

        <main className="mx-auto w-full max-w-7xl flex-1 px-4 py-6 sm:px-6">{children}</main>
      </div>
    </div>
  );
}

/**
 * Light/dark switch.
 *
 * `mounted` is not decoration: `resolvedTheme` is unknown until the client has read
 * `localStorage`, so rendering the icon before mount would show one theme and then
 * flip — the classic next-themes hydration flash.
 */
function ThemeToggle() {
  const t = useTranslations();
  const { resolvedTheme, setTheme } = useTheme();
  const [mounted, setMounted] = useState(false);

  useEffect(() => setMounted(true), []);

  const isDark = mounted && resolvedTheme === "dark";

  return (
    <button
      type="button"
      onClick={() => setTheme(isDark ? "light" : "dark")}
      className="rounded p-1.5 hover:bg-muted"
      aria-label={t("shell.toggleTheme")}
    >
      {isDark ? <Sun className="h-4 w-4" aria-hidden /> : <Moon className="h-4 w-4" aria-hidden />}
    </button>
  );
}
