import { useEffect, useRef, useState, type ComponentProps, type CSSProperties, type FormEvent, type ReactNode, type Ref } from "react";
import { AnimatePresence, motion } from "motion/react";
import { ChartNetwork, CircleAlert, KeyRound, LogOut, Monitor, Moon, Sun } from "lucide-react";
import { ToggleGroup as ToggleGroupPrimitive } from "radix-ui";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Separator } from "@/components/ui/separator";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";
import { EASE } from "./components";
import { menuEntry, NAV, NAV_GROUPS, navItem, tabsOf, type NavItem, type NavKey } from "./nav";
import { useTheme, type ThemeChoice } from "./theme";

// A section that is another's tab has no entry of its own.
const ENTRIES = NAV.filter((item) => !item.under);
const GROUPS = NAV_GROUPS.map((group) => ({ ...group, items: ENTRIES.filter((item) => item.group === group.key) }));
const BOTTOM = ENTRIES.filter((item) => item.group === "system");

/** Live state shown beside menu items, by page: a count, a spinner, a sparkline. */
export type MenuBadges = Partial<Record<NavKey, ReactNode>>;

/** A page's content area: centered, padded, its blocks rising in one after another. */
export function PageMain({ className, ...props }: ComponentProps<"main">) {
  return (
    <main
      className={cn(
        "stagger mx-auto grid w-full max-w-[1400px] min-w-0 grid-cols-[minmax(0,1fr)] content-start gap-5 p-4 lg:p-6",
        className,
      )}
      {...props}
    />
  );
}

/**
 * One menu entry: its icon on a tile in its group's hue, the pill that slides to the page shown, and its
 * ``badge`` on the right. The hue is its group's ``--hue``, for the tile and the badge alike (globals.css), set
 * on the group rather than here so a style can set it again for the page shown. ``active`` is
 * "page" on its own page, "true" on one of its tabs.
 */
function MenuLink({ item, active, badge, ref }: { item: NavItem<NavKey>; active?: "page" | "true"; badge?: ReactNode; ref?: Ref<HTMLAnchorElement> }) {
  const Icon = item.icon;
  return (
    <a
      ref={ref}
      href={item.href}
      aria-current={active}
      className={cn(
        "group relative flex h-9 shrink-0 items-center gap-2.5 rounded-lg px-2 text-sm font-medium whitespace-nowrap text-foreground/80 outline-none transition-colors hover:bg-glass-hover hover:text-foreground focus-visible:ring-[3px] focus-visible:ring-ring/50",
        active && "text-foreground hover:bg-transparent",
      )}
    >
      {/* Shared between the items, so it slides to the one chosen: beneath them all (the menu's stacking context,
          from its backdrop filter), or it would hide the items it passes over on the way. */}
      {active && (
        <motion.span
          layoutId="nav-pill"
          className="nav-pill absolute inset-0 -z-10 rounded-lg bg-glass-pill shadow-[0_1px_2px_oklch(0_0_0/0.06),0_4px_12px_-6px_var(--glass-shadow)]"
          transition={{ type: "spring", stiffness: 500, damping: 38 }}
        />
      )}
      <span className="nav-tile relative grid size-6 shrink-0 place-items-center rounded-[7px] group-hover:scale-110">
        <Icon className="size-3.5" strokeWidth={2} aria-hidden="true" />
      </span>
      <span className="relative">{item.label}</span>
      {badge && <span className="nav-end relative ml-auto flex items-center gap-1.5">{badge}</span>}
    </a>
  );
}

/** The tabs of a menu entry's section, under the page's title: links, so each has its own address. */
function SectionTabs({ entry, active }: { entry: NavKey; active: NavKey }) {
  const tabs = tabsOf(entry);
  const current = useRef<HTMLAnchorElement>(null);
  // On a narrow screen the tabs scroll sideways, as the menu does: keep the one shown in view.
  useEffect(() => {
    current.current?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [active]);
  if (!tabs.length) return null;
  return (
    <nav aria-label={navItem(entry).label} className="-mx-1 basis-full overflow-x-auto px-1">
      <div className="inline-flex h-9 items-center rounded-lg bg-muted p-[3px] text-muted-foreground">
        {tabs.map((tab) => {
          const Icon = tab.icon;
          return (
            <a
              key={tab.key}
              ref={tab.key === active ? current : undefined}
              href={tab.href}
              aria-current={tab.key === active ? "page" : undefined}
              className="inline-flex h-full items-center gap-1.5 rounded-md border border-transparent px-2.5 text-sm font-medium whitespace-nowrap text-foreground outline-none transition-[color,box-shadow] focus-visible:ring-[3px] focus-visible:ring-ring/50 aria-[current=page]:bg-background aria-[current=page]:shadow-sm dark:text-muted-foreground dark:aria-[current=page]:border-input dark:aria-[current=page]:bg-input/30 dark:aria-[current=page]:text-foreground"
            >
              <Icon className="size-3.5" aria-hidden="true" />
              {tab.tab ?? tab.label}
            </a>
          );
        })}
      </div>
    </nav>
  );
}

/** The soft gradient behind the frame; globals.css draws the blobs and moves them. */
function Sky() {
  return (
    <div className="shell-sky" aria-hidden="true">
      <span />
      <span />
      <span />
      <span />
    </div>
  );
}

/**
 * The page in place of the frame until a key opens it: the sky and the product's name over ``children`` (the
 * sign-in form, or nothing while the first answer is awaited), with no menu to reach the sections by.
 */
export function SignInFrame({ children }: { children?: ReactNode }) {
  return (
    <div className="relative isolate flex min-h-svh flex-col text-foreground">
      <Sky />
      <div className="p-4">
        <Brand />
      </div>
      {children}
    </div>
  );
}

/**
 * The frame of /admin: the menu on the left (across the top
 * on a narrow screen), frosted over a soft gradient that drifts behind it,
 * and the page, inset, with a header naming it. The class names that draw
 * nothing here are what the styles (styles/) redraw the menu by.
 */
export function Shell(props: {
  active: NavKey;
  /** On the right of the page header */
  actions?: ReactNode;
  /** Given while a key is stored: Sign out, beside the product's name (at the end of a narrow screen's strip) */
  onSignOut?: () => void;
  /** Beside the menu's items */
  badges?: MenuBadges;
  /** Above Settings at the bottom of the menu, on a wide screen: the server's health, say */
  status?: ReactNode;
  children: ReactNode;
}) {
  const page = navItem(props.active);
  const current = useRef<HTMLAnchorElement>(null);
  // The entry lit in the menu: the section's own, or the one whose tab it is, which names the page.
  const entry = menuEntry(props.active);
  const link = (item: NavItem<NavKey>) => {
    const active = item.key === entry ? (item.key === props.active ? "page" : "true") : undefined;
    return <MenuLink key={item.key} item={item} active={active} badge={props.badges?.[item.key]} ref={active ? current : undefined} />;
  };
  // On a narrow screen the menu is a strip that scrolls sideways: keep the current page in view.
  useEffect(() => {
    // A block, not an expression: newer browsers return a Promise, which React would take for a cleanup.
    current.current?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [props.active]);
  return (
    <div className="relative isolate flex min-h-svh flex-col text-foreground md:flex-row">
      <Sky />

      {/* Fixed, not sticky, on a wide screen, and a scroll root to motion (layoutScroll): it measures the pill against
          the window then, not the page. Measured against the page, a section shorter than the one left, whose scroll
          the browser cuts back, started the pill as far from its entry as the scroll changed. */}
      <motion.aside
        layoutScroll
        className="flex shrink-0 items-center gap-2 overflow-x-auto border-b border-glass-edge bg-glass p-2 backdrop-blur-xl backdrop-saturate-150 md:fixed md:inset-y-2 md:left-2 md:w-[var(--menu-width,15rem)] md:flex-col md:items-stretch md:gap-1 md:overflow-x-visible md:rounded-2xl md:border-0 md:p-3 md:shadow-[inset_0_0_0_1px_var(--glass-edge),0_10px_30px_-12px_var(--glass-shadow)]">
        {/* On a narrow screen the brand starts the strip and Sign out ends it, past Settings, away from the menu's
            first entries. */}
        <div className="flex items-center gap-1 max-md:contents md:mb-3">
          <Brand className="min-w-0" />
          {props.onSignOut && (
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  aria-label="Sign out"
                  className="shrink-0 text-muted-foreground max-md:order-last md:ml-auto"
                  onClick={props.onSignOut}
                >
                  <LogOut aria-hidden="true" />
                </Button>
              </TooltipTrigger>
              <TooltipContent>Sign out</TooltipContent>
            </Tooltip>
          )}
        </div>
        {/* On a short screen the groups scroll, and Settings stays at the bottom. */}
        <nav aria-label="Main" className="menu-groups flex gap-1 md:-mx-1 md:grid md:min-h-0 md:flex-1 md:content-start md:gap-3 md:overflow-y-auto md:px-1">
          {GROUPS.map((group) => (
            <div
              key={group.key}
              role="group"
              aria-label={group.label}
              style={{ "--hue": `var(--nav-${group.key})` } as CSSProperties}
              className="nav-group flex gap-1 md:grid md:gap-0.5"
            >
              <div className="nav-heading px-2 pb-1 text-xs font-medium text-foreground/55 max-md:hidden" aria-hidden="true">
                {group.label}
              </div>
              {group.items.map(link)}
            </div>
          ))}
        </nav>
        <div className="menu-bottom ml-auto flex shrink-0 items-center gap-2 md:ml-0 md:grid md:gap-2 md:border-t md:pt-3">
          {props.status && <div className="max-md:hidden">{props.status}</div>}
          <nav aria-label="System" style={{ "--hue": "var(--nav-system)" } as CSSProperties} className="menu-system flex md:grid">
            {BOTTOM.map(link)}
          </nav>
        </div>
      </motion.aside>

      {/* Clear of the fixed menu: its width (--menu-width, which a style may set) and the gap on its left. */}
      <div className="flex min-w-0 flex-1 flex-col md:ml-[calc(var(--menu-width,15rem)+0.5rem)] md:p-2">
        <div className="relative flex min-h-0 flex-1 flex-col bg-background md:h-[calc(100svh-1rem)] md:overflow-y-auto md:rounded-xl md:border md:shadow-[0_1px_2px_oklch(0_0_0/0.04),0_16px_40px_-16px_var(--glass-shadow)]">
          <header className="sticky top-0 z-20 flex min-h-14 flex-wrap items-center gap-x-4 gap-y-2 border-b bg-background/80 px-4 py-2.5 backdrop-blur-md backdrop-saturate-150 lg:px-6">
            <motion.div
              key={props.active}
              className="mr-auto flex min-w-0 items-center gap-3"
              initial={{ opacity: 0, x: -6 }}
              animate={{ opacity: 1, x: 0 }}
              transition={{ duration: 0.3, ease: [0.22, 1, 0.36, 1] }}
            >
              <h1 className="text-base font-semibold tracking-tight text-foreground">{navItem(entry).label}</h1>
              <Separator orientation="vertical" className="h-4! max-sm:hidden" />
              <span className="truncate text-sm text-muted-foreground max-sm:hidden">{page.blurb}</span>
            </motion.div>
            {props.actions && <div className="flex flex-wrap items-center gap-3">{props.actions}</div>}
            <SectionTabs entry={entry} active={props.active} />
          </header>
          {props.children}
        </div>
      </div>
    </div>
  );
}

// ------------------------------------- the brand, the setup page header, the theme, the sign-in form
/** The product name with its mark, linking to the dashboard. The mark is lucide's ChartNetwork in the brand's gradient,
 * still (public/favicon.svg draws it too). The styles (styles/) redraw the mark and the name through ``brand-mark``
 * and ``brand-name``. */
export function Brand({ className }: { className?: string }) {
  return (
    <a
      className={cn(
        "group flex shrink-0 items-center gap-2.5 rounded-md px-2 py-1.5 font-semibold tracking-tight text-foreground outline-none focus-visible:ring-[3px] focus-visible:ring-ring/50",
        className,
      )}
      href="/admin#/overview"
    >
      <span className="brand-mark grid size-7 place-items-center" aria-hidden="true">
        <ChartNetwork className="size-full" color="url(#brand-gradient)">
          <defs>
            <linearGradient id="brand-gradient" gradientUnits="userSpaceOnUse" x1="2" y1="0" x2="22" y2="0">
              <stop offset="0" style={{ stopColor: "var(--brand-1)" }} />
              <stop offset="1" style={{ stopColor: "var(--brand-2)" }} />
            </linearGradient>
          </defs>
        </ChartNetwork>
      </span>
      <span className="brand-name leading-tight max-md:hidden">
        AI <span className="font-light text-muted-foreground">&amp;</span> Data <span className="font-normal text-muted-foreground">Toolkit</span>
      </span>
    </a>
  );
}

/** The bar at the top of a page without the menu (setup). ``children`` go on the right. */
export function Header({ page, children }: { page: string; children?: ReactNode }) {
  return (
    <header className="sticky top-0 z-20 flex h-14 items-center gap-3 border-b bg-background/80 px-4 backdrop-blur-md backdrop-saturate-150 lg:px-6">
      <Brand className="-ml-2" />
      <span className="h-4 w-px bg-border" aria-hidden="true" />
      <span className="mr-auto text-sm text-muted-foreground">{page}</span>
      {children}
      <ThemeToggle />
    </header>
  );
}

const THEMES: [ThemeChoice, string, typeof Sun][] = [
  ["light", "Light", Sun],
  ["dark", "Dark", Moon],
  ["system", "System", Monitor],
];

/** Light, dark or the system's: three small icon buttons. */
export function ThemeToggle() {
  const { choice, setTheme } = useTheme();
  return (
    <ToggleGroupPrimitive.Root
      type="single"
      value={choice}
      onValueChange={(value) => value && setTheme(value as ThemeChoice)}
      aria-label="Theme"
      className="inline-flex h-8 w-fit items-center gap-0.5 rounded-lg bg-muted p-0.5"
    >
      {THEMES.map(([value, label, Icon]) => (
        <Tooltip key={value}>
          <TooltipTrigger asChild>
            <ToggleGroupPrimitive.Item
              value={value}
              aria-label={label}
              className="relative grid h-7 w-7 place-items-center rounded-md text-muted-foreground outline-none transition-colors hover:text-foreground focus-visible:ring-[3px] focus-visible:ring-ring/50 data-[state=on]:text-foreground"
            >
              {choice === value && (
                <motion.span
                  layoutId="theme-pill"
                  className="absolute inset-0 rounded-md bg-background shadow-xs dark:bg-input/40"
                  transition={{ type: "spring", stiffness: 500, damping: 36 }}
                />
              )}
              <Icon className="relative size-3.5" />
            </ToggleGroupPrimitive.Item>
          </TooltipTrigger>
          <TooltipContent>{label}</TooltipContent>
        </Tooltip>
      ))}
    </ToggleGroupPrimitive.Root>
  );
}

/** The form a key is typed into, inside SignInFrame. */
export function LoginForm(props: {
  title: string;
  description: ReactNode;
  submitLabel: string;
  message: string;
  onSubmit(key: string): void;
}) {
  const [key, setKey] = useState("");
  const submit = (event: FormEvent) => {
    event.preventDefault();
    props.onSubmit(key);
    setKey("");
  };
  return (
    <section className="mx-auto w-full max-w-sm px-4 py-[12vh]">
      <motion.div
        initial={{ opacity: 0, y: 16, scale: 0.98 }}
        animate={{ opacity: 1, y: 0, scale: 1 }}
        transition={{ duration: 0.45, ease: EASE }}
      >
        <Card className="shadow-lg">
          <CardHeader>
            <span
              className="mb-3 grid size-10 place-items-center rounded-xl bg-linear-135 from-brand-1 to-brand-2 text-white shadow-[0_6px_16px_-4px_var(--brand-1)]"
              aria-hidden="true"
            >
              <KeyRound className="size-5" />
            </span>
            <CardTitle className="text-lg">{props.title}</CardTitle>
            <CardDescription className="leading-relaxed">{props.description}</CardDescription>
          </CardHeader>
          <CardContent>
            <form className="grid gap-3" onSubmit={submit}>
              <Input
                type="password"
                autoComplete="current-password"
                aria-label={props.title}
                aria-invalid={Boolean(props.message) || undefined}
                placeholder="••••••••••••"
                required
                autoFocus
                value={key}
                onChange={(e) => setKey(e.target.value)}
              />
              <AnimatePresence initial={false}>
                {props.message && (
                  <motion.p
                    key={props.message}
                    className="flex items-center gap-1.5 text-sm text-destructive"
                    initial={{ opacity: 0, x: -6 }}
                    animate={{ opacity: 1, x: [0, -4, 4, -2, 0] }}
                    exit={{ opacity: 0 }}
                    transition={{ duration: 0.35 }}
                  >
                    <CircleAlert className="size-4 shrink-0" aria-hidden="true" />
                    {props.message}
                  </motion.p>
                )}
              </AnimatePresence>
              <Button type="submit" className="w-full">
                {props.submitLabel}
              </Button>
            </form>
          </CardContent>
        </Card>
      </motion.div>
    </section>
  );
}
