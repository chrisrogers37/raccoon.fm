import { useEffect, useRef, useState, useSyncExternalStore, type FormEvent } from "react";
import { Button, Input } from "../../components/ui/controls";
import { suggestAddress } from "./email-typo";
import { readWaitlistEnabled, submitWaitlistRequest } from "./waitlist-api";

const registeredKey = "raccoon-waitlist-registered";
let registeredInMemory = false;

function registered() {
  try {
    return localStorage.getItem(registeredKey) === "true" || registeredInMemory;
  } catch {
    return registeredInMemory;
  }
}

function subscribe(listener: () => void) {
  window.addEventListener("storage", listener);
  window.addEventListener(registeredKey, listener);
  return () => {
    window.removeEventListener("storage", listener);
    window.removeEventListener(registeredKey, listener);
  };
}

function markRegistered() {
  try {
    localStorage.setItem(registeredKey, "true");
  } catch {
    registeredInMemory = true;
  }
  window.dispatchEvent(new Event(registeredKey));
}

type Availability = "checking" | "open" | "closed" | "unavailable";
type FormStatus = "idle" | "sending" | "joined" | "unavailable" | "busy" | "error";

export function useWaitlistStatus() {
  const [availability, setAvailability] = useState<Availability>("checking");
  useEffect(() => {
    const controller = new AbortController();
    void readWaitlistEnabled(controller.signal).then((open) => {
      if (!controller.signal.aborted) setAvailability(open ? "open" : "closed");
    }, () => {
      if (!controller.signal.aborted) setAvailability("unavailable");
    });
    return () => controller.abort();
  }, []);
  return availability;
}

export function WaitlistForm({
  availability,
  variant = "hero",
}: {
  availability: Availability;
  variant?: "hero" | "footer";
}) {
  const id = variant === "hero" ? "waitlist" : "waitlist-footer";
  const input = useRef<HTMLInputElement>(null);
  const sending = useRef(false);
  const focusInput = useRef(false);
  const [state, setState] = useState<FormStatus>("idle");
  const [email, setEmail] = useState("");
  const [editingRememberedSignup, setEditingRememberedSignup] = useState(false);
  const [signedUpAs, setSignedUpAs] = useState<string | null>(null);
  const [suggestion, setSuggestion] = useState<string | undefined>();
  const hasRegistered = useSyncExternalStore(subscribe, registered, () => false);
  const seenBefore = state === "idle" && hasRegistered && signedUpAs === null && !editingRememberedSignup;

  useEffect(() => {
    if (!focusInput.current || !input.current) return;
    focusInput.current = false;
    input.current.focus();
    input.current.select();
  }, [state, editingRememberedSignup]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (sending.current) return;
    const address = email.trim();
    if (!suggestion) {
      const corrected = suggestAddress(address);
      if (corrected) {
        setState("idle");
        setSuggestion(corrected);
        return;
      }
    }
    setSuggestion(undefined);
    sending.current = true;
    setState("sending");
    try {
      const result = await submitWaitlistRequest({ email: address });
      if (result === "accepted") {
        setSignedUpAs(address);
        setState("joined");
        markRegistered();
      } else {
        setState(result === "refused" ? "error" : result);
      }
    } catch {
      setState("error");
    } finally {
      sending.current = false;
    }
  }

  const heading = variant === "hero" ? "Join the waitlist" : "Start digging";
  const message = state === "busy" ? "The waitlist is busy. Please try again in a minute."
    : state === "error" ? "We couldn’t confirm your request. Check your email address and try again." : null;
  return (
    <section className="sh-waitlist" aria-labelledby={`${id}-title`} id={id}>
      <h2 id={`${id}-title`}>{heading}</h2>
      {state === "joined" || seenBefore ? (
        <div role="status">
          <p><strong>{seenBefore ? "You’re already on the list!" : "You’re on the list!"}</strong></p>
          <p>We invite people in small batches. If invited, you’ll hear from us at that address.</p>
          {seenBefore && availability === "open" && (
            <button className="sh-public-text-link" type="button" onClick={() => {
              focusInput.current = true;
              setEditingRememberedSignup(true);
            }}>Use another email address</button>
          )}
          {state === "joined" && signedUpAs && <p>
            Signed up as <strong className="sh-waitlist-address">{signedUpAs}</strong>.{" "}
            <button className="sh-public-text-link" type="button" onClick={() => {
              focusInput.current = true;
              setState("idle");
            }}>Wrong address?</button>
          </p>}
        </div>
      ) : (
        <>
          {availability === "checking" && <noscript><p>Enable JavaScript to join the waitlist.</p></noscript>}
          {(availability === "closed" || state === "unavailable") && <p role="status">The waitlist is currently closed.</p>}
          {availability === "unavailable" && <p role="status">The waitlist is temporarily unavailable. Try refreshing the page.</p>}
          {availability === "open" && state !== "unavailable" && <>
            <p className="sh-landing-data-note">
              Use your Google email for the invitation. Playlist tools require Spotify Premium and a Spotify app you own.{" "}
              <a href="/privacy#data-we-collect" target="_blank" rel="noopener noreferrer">Privacy Policy</a>
            </p>
            <form className="sh-landing-connect" method="post" onSubmit={(event) => void submit(event)}>
              <label className="sh-field">
                <span className="sh-field-label">Email address</span>
                <Input ref={input} name="email" type="email" autoComplete="email" placeholder="you@example.com"
                  required maxLength={254} value={email} readOnly={state === "sending"}
                  aria-describedby={suggestion || message ? `${id}-feedback` : undefined}
                  onChange={(event) => {
                    setEmail(event.currentTarget.value);
                    setSuggestion(undefined);
                    setState("idle");
                  }}
                />
              </label>
              <Button type="submit" busy={state === "sending"}>{state === "sending" ? "Joining…" : "Join the waitlist"}</Button>
              {message && <p role="alert" id={`${id}-feedback`}>{message}</p>}
              {suggestion && <p role="status" id={`${id}-feedback`}>
                Did you mean <button type="button" className="sh-public-text-link" onClick={() => {
                  setEmail(suggestion);
                  setSuggestion(undefined);
                  input.current?.focus();
                }}>{suggestion}</button>?
              </p>}
            </form>
          </>}
        </>
      )}
    </section>
  );
}
