import assert from "node:assert/strict";
import test from "node:test";
import { restoreFocus } from "../src/a11y/focus.ts";

class HTMLElement {
  isConnected = true;
  constructor(tabIndex) {
    this.tabIndex = tabIndex;
  }
  closest() {
    return null;
  }
  matches() {
    return false;
  }
  focus() {
    document.activeElement = this;
  }
}
/** A page whose panel heading has the focus. `frame` lets the browser draw. */
function page(t) {
  const frames = [],
    body = new HTMLElement(-1),
    heading = new HTMLElement(-1);
  const globals = {
    HTMLElement,
    document: { body, activeElement: heading },
    requestAnimationFrame: (run) => frames.push(run),
  };
  for (const [name, value] of Object.entries(globals)) {
    globalThis[name] = value;
    t.after(() => delete globalThis[name]);
  }
  return {
    body,
    trigger: new HTMLElement(0),
    control: new HTMLElement(0),
    frame: () => frames.splice(0).forEach((run) => run()),
  };
}

test("closing a panel returns the focus to the control that opened it", (t) => {
  const { body, trigger, frame } = page(t);
  restoreFocus(trigger, null);
  body.focus(); // The panel has gone, and its heading with it.
  frame();
  assert.equal(document.activeElement, trigger);
});

test("a control that somebody has moved to in the meantime keeps the focus", (t) => {
  const { control, trigger, frame } = page(t);
  restoreFocus(trigger, null);
  control.focus();
  frame();
  assert.equal(document.activeElement, control);
});

test("the heading of the panel underneath hands the focus on to the control", (t) => {
  const { trigger, frame } = page(t);
  restoreFocus(trigger, null);
  new HTMLElement(-1).focus();
  frame();
  assert.equal(document.activeElement, trigger);
});

test("without a move, a control that has the focus already hands it on as before", (t) => {
  const { control, trigger, frame } = page(t);
  control.focus();
  restoreFocus(trigger, null);
  frame();
  assert.equal(document.activeElement, trigger);
});

test("a control that has gone leaves the focus to the fallback", (t) => {
  const { body, control, trigger, frame } = page(t);
  trigger.isConnected = false;
  restoreFocus(trigger, control);
  body.focus();
  frame();
  assert.equal(document.activeElement, control);
});

test("of two panels that close together, the last one returns the focus", (t) => {
  const { body, control, trigger, frame } = page(t);
  const gone = new HTMLElement(0);
  gone.isConnected = false;
  restoreFocus(gone, control);
  restoreFocus(trigger, null);
  body.focus();
  frame();
  assert.equal(document.activeElement, trigger);
});
