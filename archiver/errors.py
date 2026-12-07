"""Errors whose messages are safe to print. They never include secret values."""


class BucketUnavailable(Exception):
    """The R2 bucket is missing or the credentials were rejected."""


class R2NotFound(Exception):
    """An R2 object or prefix does not exist."""


class R2Error(Exception):
    """An R2 request failed. The message names the operation, not the credentials."""


class ManifestError(Exception):
    """The bucket index cannot be trusted, so the run must stop."""


class GitHubError(Exception):
    """A GitHub request failed. The message does not include the token."""
