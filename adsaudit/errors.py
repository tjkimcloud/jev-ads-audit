"""Errors the CLI reports as a plain message (exit code 2) instead of a traceback."""


class UserError(Exception):
    """Something the user can fix: bad config, missing workspace, existing folder."""
