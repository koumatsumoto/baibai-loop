"""Safe error categories for inspecting already retained TradingView results."""


class FetchError(RuntimeError):
    """A provider or accounting failure; never a canonical missing observation."""


class ProviderHTTPError(FetchError):
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__("TradingView provider HTTP error")


class ProviderPayloadError(FetchError):
    reason = "malformed_envelope"

    def __init__(self) -> None:
        super().__init__("TradingView provider payload failed validation")
