"""Unexpected failures reach Sentry once, with their stack.

report_failure logs a failure's line, which names only the exception's type,
then sends the exception itself to Sentry. Sentry's logging integration would
make a second event from that line, without the stack, so the app's before_send
hook drops it (see sent_separately); logged first, the line still rides along
on the exception's event as a breadcrumb. Nothing is sent without SENTRY_DSN.
"""

# The leading underscore keeps the marker out of the record's Sentry extras.
_SENT_TO_SENTRY = "_sent_to_sentry"


def report_failure(log, error, message, *args):
    """Log message through log (such as logger.warning), then send error to Sentry with its stack."""
    log(message, *args, extra={_SENT_TO_SENTRY: True}, stacklevel=2)
    try:
        import sentry_sdk
    except ImportError:
        return
    sentry_sdk.capture_exception(error)


def sent_separately(hint):
    """True for an event Sentry's logging integration made from a report_failure line."""
    return getattr((hint or {}).get("log_record"), _SENT_TO_SENTRY, False)
