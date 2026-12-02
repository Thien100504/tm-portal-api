"""Values from requests, made safe to log."""


def one_line(value: object) -> str:
    """The value as one line: a line break in a request value could forge
    extra log entries (CodeQL py/log-injection)."""
    return str(value).replace("\r", "\\r").replace("\n", "\\n")
