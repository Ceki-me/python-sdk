class CekiError(Exception):
    pass


class AuthFailed(CekiError):
    pass


class RateLimitExceeded(CekiError):
    def __init__(self, retry_after: float = 1.0, message: str = "rate_limit"):
        super().__init__(message)
        self.retry_after = retry_after


class InsufficientFunds(CekiError):
    pass


class SessionEnded(CekiError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class CdpUnrecoverable(CekiError):
    def __init__(self, last_error: str):
        super().__init__(last_error)
        self.last_error = last_error


class ConnectionLost(CekiError):
    pass


class ChatSendFailed(CekiError):
    def __init__(self, status: int, message: str):
        super().__init__(f"chat send failed [{status}]: {message}")
        self.status = status
        self.message_text = message


class ProviderOffline(CekiError):
    pass


class ProviderDisconnected(CekiError):
    """Provider's browser disconnected during rental and didn't reconnect within grace period."""
    pass


class SessionNotFound(CekiError):
    pass


class SessionExpired(SessionNotFound):
    pass


class NotOwner(CekiError):
    pass


class CaptchaError(CekiError):
    pass


class CaptchaTimeoutError(CaptchaError):
    def __init__(self, phase: str):
        super().__init__(f"captcha timeout: {phase}")
        self.phase = phase


class CloudflareChallengeError(CekiError):
    """The target refused the request or a Cloudflare interstitial could not
    be cleared.

    ``kind`` says which shape of refusal it was:

      - ``ip``           egress IP burned ("Humans only" / 1020 / network security)
      - ``geo``          the target does not serve the egress region
      - ``verification`` "Additional Verification Required", no widget to click
      - ``unknown``      the page could not be read at all (CDP failure), or
                         the challenge did not clear
    """

    def __init__(self, kind: str, message: str | None = None):
        if message is None:
            message = (
                "cloudflare page state unreadable"
                if kind == "unknown"
                else f"cloudflare blocked ({kind})"
            )
        super().__init__(message)
        self.kind = kind
