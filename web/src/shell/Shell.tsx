import { useEffect, useRef } from "react";
import type { ReactNode } from "react";
import { Link, NavLink, useLocation, useNavigationType } from "react-router";
import { copyrightYear, publicPage } from "../pages/public/meta";
const destinations = [
  ["Library", "/library"],
  ["Workshop", "/workshop"],
  ["Routines", "/routines"],
  ["Activity", "/activity"],
  ["Settings", "/settings"],
] as const;
// One flex item, so the .sh-brand gap never comes before the .fm.
function Wordmark() {
  return (
    <span>
      raccoon<span className="sh-text-accent">.fm</span>
    </span>
  );
}
function Brand() {
  return (
    <Link className="sh-brand" to="/" aria-label="raccoon.fm home">
      <img
        className="sh-brand-mark"
        src="/images/mark.svg"
        width="34"
        height="34"
        alt=""
      />
      <Wordmark />
    </Link>
  );
}
export function Navigation() {
  const menu = useRef<HTMLDetailsElement>(null),
    location = useLocation();
  useEffect(() => {
    if (menu.current) menu.current.open = false;
  }, [location]);
  const links = (
    <ul className="sh-app-links">
      {destinations.map(([name, path]) => (
        <li key={path}>
          <NavLink to={path}>{name}</NavLink>
        </li>
      ))}
    </ul>
  );
  return (
    <nav className="sh-app-nav" aria-label="Main navigation">
      <div className="sh-container">
        <div className="sh-app-nav-desktop">
          <Brand />
          {links}
        </div>
        <details ref={menu} className="sh-app-menu">
          <summary>
            <span className="sh-brand" aria-hidden="true">
              <Wordmark />
            </span>
            <span className="sh-app-current">
              {
                destinations.find(([, path]) =>
                  location.pathname.startsWith(path),
                )?.[0]
              }
            </span>
            <span className="sh-app-menu-label">
              Menu <span aria-hidden="true">⌄</span>
            </span>
          </summary>
          {links}
        </details>
      </div>
    </nav>
  );
}
export function Footer({ isPublic = false }: { isPublic?: boolean } = {}) {
  return (
    <footer className="sh-footer">
      <div className="sh-container sh-footer-inner">
        <div>
          <p>raccoon.fm is an independent app, unaffiliated with Spotify.</p>
          <p>© {copyrightYear} raccoon.fm. All rights reserved.</p>
        </div>
        <nav className="sh-nav-links" aria-label="Legal navigation">
          {isPublic && <NavLink to="/signin" end>Sign in</NavLink>}
          <NavLink to="/terms" end>
            Terms of Service
          </NavLink>
          <NavLink to="/privacy" end>
            Privacy Policy
          </NavLink>
        </nav>
      </div>
    </footer>
  );
}
function RouteFocus() {
  const location = useLocation();
  const navigationType = useNavigationType();
  useEffect(() => {
    const main = document.querySelector<HTMLElement>("#main-content");
    if (!main) return;
    let lastHeading: HTMLElement | null = null;
    const apply = () => {
      const heading = Array.from(main.querySelectorAll<HTMLElement>("h1")).find(
        (node) => !node.closest("[hidden],[inert]"),
      );
      if (!heading || heading === lastHeading) return;
      lastHeading = heading;
      document.title =
        publicPage(location.pathname)?.title ??
        `${heading.textContent ?? "raccoon.fm"} · raccoon.fm`;
      let fragment: HTMLElement | null = null;
      try {
        if (location.hash)
          fragment = document.getElementById(
            decodeURIComponent(location.hash.slice(1)),
          );
      } catch {
        /* Malformed fragment input falls back to the route heading. */
      }
      if (fragment && !fragment.closest("[hidden],[inert]")) {
        if (!fragment.hasAttribute("tabindex")) fragment.tabIndex = -1;
        fragment.focus({ preventScroll: true });
        fragment.scrollIntoView({ behavior: "instant" });
      } else {
        heading.focus({ preventScroll: true });
        // Native reload/back history keeps its scroll restoration. New route
        // destinations begin at their heading rather than a previous page's footer.
        if (navigationType !== "POP")
          window.scrollTo({ top: 0, behavior: "instant" });
      }
    };
    apply();
    const observer = new MutationObserver(apply);
    // The whole page can be hidden from above main while a restored page is checked.
    observer.observe(document.body, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["hidden", "inert"],
    });
    return () => observer.disconnect();
  }, [location.pathname, location.hash, navigationType]);
  return null;
}
export function AppShell({ children }: { children: ReactNode }) {
  return (
    <div className="sh-shell sh-app-shell">
      <a className="sh-skip-link" href="#main-content">
        Skip to main content
      </a>
      <Navigation />
      <main id="main-content" tabIndex={-1}>
        {children}
      </main>
      <Footer />
      <RouteFocus />
    </div>
  );
}
export function PublicShell({ children }: { children: ReactNode }) {
  return (
    <div className="sh-shell sh-public-shell">
      <a className="sh-skip-link" href="#main-content">
        Skip to main content
      </a>
      <header className="sh-public-nav">
        <div className="sh-container sh-nav-inner">
          <Brand />
          <nav className="sh-nav-links" aria-label="Public navigation">
            <NavLink to="/signin" end>Sign in</NavLink>
            <Link to="/#waitlist" className="sh-button sh-public-waitlist-link" aria-label="Join the waitlist"><span>Join <span className="sh-public-waitlist-the">the </span>waitlist</span></Link>
            <NavLink to="/guide" end>Guide</NavLink>
            <NavLink to="/terms" end>
              Terms
            </NavLink>
            <NavLink to="/privacy" end>
              Privacy
            </NavLink>
          </nav>
        </div>
      </header>
      <main id="main-content" tabIndex={-1}>
        {children}
      </main>
      <Footer isPublic />
      <RouteFocus />
    </div>
  );
}
