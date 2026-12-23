from datetime import datetime, timedelta, timezone
import jwt
from fastapi import Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from app.config import settings

bearer_scheme = HTTPBearer(auto_error=False)

class AppError(Exception):
    def __init__(self, status_code: int, code: str, message: str, details: dict | None = None):
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}

def create_token(user_id: str, role: str) -> str:
    payload = {
        "sub": user_id,
        "role": role,
        "exp": datetime.now(timezone.utc) + timedelta(hours=24),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)

def get_current_user(creds: HTTPAuthorizationCredentials = Depends(bearer_scheme)) -> dict:
    if not creds:
        raise AppError(401, "UNAUTHORIZED", "Missing Bearer token")
    try:
        payload = jwt.decode(creds.credentials, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
        return {"id": payload["sub"], "role": payload["role"]}
    except jwt.PyJWTError:
        raise AppError(401, "INVALID_TOKEN", "Token is invalid or expired")

def require_roles(*allowed_roles: str):
    def checker(user: dict = Depends(get_current_user)):
        if user["role"] not in allowed_roles:
            raise AppError(403, "FORBIDDEN", f"Role '{user['role']}' is not allowed")
        return user
    return checker