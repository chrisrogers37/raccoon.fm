"""Take the client address from the site's edge, for requests the edge forwarded.

The site's Vercel Routing Middleware sets two request headers on the paths it
forwards to the api: X-Raccoon-Visitor-Authorization, the visitor's address, and
X-Raccoon-Origin-Authorization, a value shared only by it and the api (EDGE_ORIGIN_SECRET,
or EDGE_ORIGIN_SECRET_NEXT while the value changes).
"""

import hmac
import ipaddress

# The WSGI environ keys of the two request headers.
ORIGIN_KEY = "HTTP_X_RACCOON_ORIGIN_AUTHORIZATION"
VISITOR_KEY = "HTTP_X_RACCOON_VISITOR_AUTHORIZATION"


class EdgeVisitorAddress:
    """Set REMOTE_ADDR to the edge visitor address after verifying the shared value.

    Installed inside ProxyFix, so it decides after ProxyFix has set REMOTE_ADDR
    from the forwarded address. Both headers are removed from every request.
    A request without the value, or whose visitor address is not one IP
    address, keeps the address ProxyFix set.
    """

    def __init__(self, app, config):
        self.app = app
        self.config = config

    def __call__(self, environ, start_response):
        origin = environ.pop(ORIGIN_KEY, None)
        visitor = environ.pop(VISITOR_KEY, None)
        if origin is not None and visitor is not None and self._from_edge(origin):
            address = _one_address(visitor)
            if address is not None:
                environ["REMOTE_ADDR"] = address
        return self.app(environ, start_response)

    def _from_edge(self, origin):
        try:
            presented = origin.encode("latin-1")
        except UnicodeEncodeError:
            return False
        accepted = [
            value.encode()
            for value in (self.config.get("EDGE_ORIGIN_SECRET"), self.config.get("EDGE_ORIGIN_SECRET_NEXT"))
            if value
        ]
        # Every value is compared, so the time taken doesn't depend on which one matches.
        return any([hmac.compare_digest(presented, value) for value in accepted])


def _one_address(value):
    """The value as one IP address in its standard form, or None."""
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if address.version == 6 and address.scope_id:
        return None
    return str(address)
