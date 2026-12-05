"""Domain errors for the cross-market voucher settlement service."""


class ServiceError(Exception):
    def __init__(self, code: str, message: str, http_status: int = 400, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details = details or {}

    def to_dict(self) -> dict:
        return {"error": {"code": self.code, "message": self.message, "details": self.details}}


class NotFound(ServiceError):
    def __init__(self, kind: str, key: str):
        super().__init__("NOT_FOUND", f"{kind} '{key}' 不存在", 404, {"kind": kind, "key": key})


class Conflict(ServiceError):
    def __init__(self, code: str, message: str, details=None):
        super().__init__(code, message, 409, details)


class Unprocessable(ServiceError):
    def __init__(self, code: str, message: str, details=None):
        super().__init__(code, message, 422, details)
