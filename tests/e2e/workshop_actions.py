"""Shared Workshop gestures for the Python browser tests."""

import re

from playwright.sync_api import Error, expect


def active_panel(page):
    return page.locator("section.sh-task-panel:not([hidden])")


def draft_rows(page):
    return page.locator("ol[aria-label='Draft tracks'] > [data-occurrence]")


def open_tool(page, label):
    tool = page.get_by_role("button", name=label, exact=True)
    direct = tool.is_visible()
    path = "direct button" if direct else "Playlist tools chooser"
    panel = active_panel(page)
    try:
        if not direct:
            page.get_by_role("button", name="Playlist tools", exact=True).click()
            tool = panel.get_by_role("button", name=label, exact=True)
        tool.click()
        expect(panel.get_by_role("heading", name=label, exact=True)).to_be_visible()
    except (Error, AssertionError) as exc:
        raise AssertionError(f"Could not open Workshop tool {label!r} via {path}") from exc


def close_tool(page):
    panel = active_panel(page)
    stack = page.locator("section.sh-task-panel")
    while panel.count():
        depth = stack.count()
        panel.get_by_role("button", name="Close", exact=True).click()
        expect(stack).to_have_count(depth - 1)


def choose_remove_from_draft(page, index=0):
    """Choose removal and return the exact row while any confirmation is open."""
    rows = draft_rows(page)
    occurrence = rows.nth(index).evaluate("row => CSS.escape(row.dataset.occurrence)")
    row = rows.and_(page.locator(f"[data-occurrence={occurrence}]"))
    row.get_by_role("button", name=re.compile("^Actions for ")).click()
    page.locator("#workshop-selection").get_by_role("button", name="Remove from draft", exact=True).click()
    return row


def remove_draft_row(page, index=0):
    expect(choose_remove_from_draft(page, index)).to_have_count(0)
