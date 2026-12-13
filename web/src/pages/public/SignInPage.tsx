import { useEffect, useRef, useState } from "react";
import { Link, useLocation } from "react-router";
import { Button, ConsentCheckbox } from "../../components/ui/controls";

const notices = {
  not_admitted: "This Google account needs an invitation. If you have one, open the link in your email and sign in with the Google account that received it.",
  claim_refused: "We couldn’t use that invitation. Check your email for your latest invitation and sign in with the Google account that received it.",
} as const;

export function SignInPage() {
  const { search } = useLocation();
  const [next, setNext] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  // The pre-rendered document is shared across all query strings.
  useEffect(() => {
    const params = new URLSearchParams(search);
    const wanted = params.get("next");
    // Fixed destinations only: the waitlist, or a pending agent request's opaque reference.
    setNext(wanted === "waitlist" || /^agent-[A-Za-z0-9_-]{22}$/u.test(wanted ?? "") ? wanted : null);
    const code = params.get("error");
    setNotice(code === "not_admitted" || code === "claim_refused" ? notices[code] : null);
  }, [search]);

  return (
    <div className="sh-landing sh-container">
      <section className="sh-signin" aria-labelledby="signin-title">
        <Link to="/">← Back to raccoon.fm</Link>
        <h1 id="signin-title">Sign in to raccoon.fm</h1>
        {notice && <p role="alert">{notice}</p>}
        <ConnectForm next={next} />
        <p>New here? raccoon.fm is invite-only for now. <Link to="/#waitlist">Join the waitlist</Link></p>
      </section>
    </div>
  );
}

function ConnectForm({ next }: { next: string | null }) {
  const [consent, setConsent] = useState(false),
    [enhanced, setEnhanced] = useState(false);
  const checkbox = useRef<HTMLInputElement>(null);
  useEffect(() => {
    setEnhanced(true);
    const update = () => setConsent(checkbox.current?.checked ?? false);
    update();
    window.addEventListener("pageshow", update);
    return () => window.removeEventListener("pageshow", update);
  }, []);
  return (
    <form
      action="/login"
      method="get"
      className="sh-landing-connect"
      data-navigation
    >
      {next && <input type="hidden" name="next" value={next} />}
      <ConsentCheckbox
        id="legal-consent"
        className="sh-landing-consent"
        inputRef={checkbox}
        checked={consent}
        onChange={setConsent}
      />
      <Button
        type="submit"
        id="login-button"
        className="sh-landing-connect-button"
        disabled={enhanced && !consent}
      >
        Continue with Google{" "}
        <svg className="sh-landing-icon" viewBox="0 0 24 24" aria-hidden="true">
          <path d="M4 12h16m-6-6 6 6-6 6" />
        </svg>
      </Button>
    </form>
  );
}
