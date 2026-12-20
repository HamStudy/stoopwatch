"""Browser URL identifiers from already-authorized native Sentry objects."""

from urllib.parse import quote


def organization_segment(organization, fallback=None):
    """Use the slug so Sentry's customer-domain authorization accepts the URL."""
    value = getattr(organization, "slug", None) or getattr(organization, "id", None) or fallback
    if value is None:
        raise ValueError("An authorized organization is required to compose its URL")
    return quote(str(value), safe="")
