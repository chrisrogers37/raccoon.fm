import {
  createContext,
  useCallback,
  useContext,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import type { ReactNode } from "react";
import { Button } from "../ui/controls";
import { restoreFocus } from "../../a11y/focus";
export type ConfirmOptions = {
  title: string;
  message: string;
  details?: ReactNode;
  /** The id of an element in the details that is read out with the message. */
  describedBy?: string;
  confirmLabel?: string;
  cancelLabel?: string;
  danger?: boolean;
};
/** One of several ways to go on. The first is selected when the dialog opens. */
export type Choice = { value: string; label: string; help: string; confirmLabel?: string };
export type ChoiceOptions = ConfirmOptions & { choices: readonly Choice[] };
type Pending = ConfirmOptions & {
  choices?: readonly Choice[];
  resolve: (choice: string | null) => void;
  trigger: HTMLElement | null;
};
const Context = createContext<{
  confirm: (options: ConfirmOptions) => Promise<boolean>;
  /** The value of the confirmed choice, or null. */
  choose: (options: ChoiceOptions) => Promise<string | null>;
  open: boolean;
}>({ confirm: async () => false, choose: async () => null, open: false });
export function ConfirmProvider({ children }: { children: ReactNode }) {
  const [pending, setPending] = useState<Pending | null>(null),
    [choice, setChoice] = useState("");
  const pendingRef = useRef<Pending | null>(null),
    dialog = useRef<HTMLDialogElement>(null),
    cancel = useRef<HTMLButtonElement>(null);
  const pointerOnBackdrop = useRef(false);
  const ask = useCallback((options: ConfirmOptions & Partial<ChoiceOptions>) => {
    if (pendingRef.current) return Promise.resolve(null);
    return new Promise<string | null>((resolve) => {
      const value = {
        ...options,
        resolve,
        trigger:
          document.activeElement instanceof HTMLElement
            ? document.activeElement
            : null,
      };
      pendingRef.current = value;
      setChoice(options.choices?.[0]?.value ?? "");
      setPending(value);
    });
  }, []);
  const confirm = useCallback(async (options: ConfirmOptions) => (await ask(options)) !== null, [ask]);
  const finish = (accepted: boolean) => {
    const current = pendingRef.current;
    if (!current) return;
    dialog.current?.close();
    pendingRef.current = null;
    setPending(null);
    current.resolve(accepted ? choice : null);
    restoreFocus(
      current.trigger,
      document.querySelector<HTMLElement>("#main-content h1"),
    );
  };
  useLayoutEffect(() => {
    if (pending && dialog.current && !dialog.current.open) {
      dialog.current.showModal();
      cancel.current?.focus();
    }
  }, [pending]);
  return (
    <Context value={{ confirm, choose: ask, open: !!pending }}>
      {children}
      <dialog
        ref={dialog}
        className="sh-task-panel sh-panel-modal sh-confirm-dialog"
        aria-labelledby="confirm-title"
        aria-describedby={`confirm-message ${pending?.describedBy ?? ""}`.trim()}
        onKeyDown={(event) => {
          if (event.key !== "Tab") return;
          const controls = Array.from(
            event.currentTarget.querySelectorAll<HTMLElement>(
              'button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), a[href], [tabindex="0"]',
            ),
          ).filter((control) => control.getClientRects().length > 0);
          const first = controls[0],
            last = controls.at(-1);
          if (!first || !last) {
            event.preventDefault();
            return;
          }
          if (
            event.shiftKey &&
            (document.activeElement === first ||
              !event.currentTarget.contains(document.activeElement))
          ) {
            event.preventDefault();
            last.focus();
          } else if (
            !event.shiftKey &&
            (document.activeElement === last ||
              !event.currentTarget.contains(document.activeElement))
          ) {
            event.preventDefault();
            first.focus();
          }
        }}
        onCancel={(event) => {
          event.preventDefault();
          finish(false);
        }}
        onPointerDown={(event) => {
          pointerOnBackdrop.current = event.target === event.currentTarget;
        }}
        onClick={(event) => {
          if (pointerOnBackdrop.current && event.target === event.currentTarget)
            finish(false);
          pointerOnBackdrop.current = false;
        }}
      >
        <div className="sh-panel-header">
          <h2 id="confirm-title">{pending?.title}</h2>
        </div>
        <div className="sh-panel-body">
          <p id="confirm-message">{pending?.message}</p>
          {pending?.details}
          {pending?.choices && (
            <fieldset className="sh-confirm-choices" aria-labelledby="confirm-title">
              {pending.choices.map(({ value, label, help }) => (
                <div key={value}>
                  <input
                    type="radio"
                    name="confirm-choice"
                    id={`confirm-${value}`}
                    aria-describedby={`confirm-${value}-help`}
                    checked={choice === value}
                    onChange={() => setChoice(value)}
                  />
                  <label htmlFor={`confirm-${value}`}>{label}</label>
                  <p className="sh-field-help" id={`confirm-${value}-help`}>{help}</p>
                </div>
              ))}
            </fieldset>
          )}
        </div>
        <div className="sh-panel-footer">
          <button
            className="sh-button-secondary"
            ref={cancel}
            onClick={() => finish(false)}
          >
            {pending?.cancelLabel ?? "Cancel"}
          </button>
          <Button
            variant={pending?.danger ? "danger" : "primary"}
            onClick={() => finish(true)}
          >
            {pending?.choices?.find(({ value }) => value === choice)?.confirmLabel ?? pending?.confirmLabel ?? "Continue"}
          </Button>
        </div>
      </dialog>
    </Context>
  );
}
export const useConfirm = () => useContext(Context);
