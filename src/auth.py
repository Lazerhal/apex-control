import hmac
from datetime import datetime, timedelta, timezone
from typing import Optional
from jose import JWTError, jwt
from passlib.context import CryptContext
from fastapi import Depends, HTTPException, status, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from src.config import get_settings

settings = get_settings()

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
security = HTTPBearer(auto_error=False)

def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (expires_delta or timedelta(hours=settings.jwt_expire_hours))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)

def verify_token(token: str) -> Optional[dict]:
    try:
        payload = jwt.decode(token, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])
        return payload
    except JWTError:
        return None

async def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security)
) -> dict:
    # Check Authorization header
    token = None
    if credentials:
        token = credentials.credentials
    
    # Also check cookie as fallback
    if not token:
        token = request.cookies.get("apex_token")
    
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    payload = verify_token(token)
    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        )
    
    return payload

# Optional dependency — for routes that work authenticated or not
async def get_optional_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security)
) -> Optional[dict]:
    try:
        return await get_current_user(request, credentials)
    except HTTPException:
        return None


def _same_key(sent: str, key: str) -> bool:
    # compare_digest takes the same time wherever the keys differ
    return bool(key) and hmac.compare_digest(sent.encode(), key.encode())


async def get_current_user_or_bot(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security)
) -> dict:
    """Accepts either a valid JWT token or the bot auth header (X-Bot-Auth).

    X-Bot-Auth holds APEX_INTERNAL_KEY, shared by APEX's own parts, or APEX_OWNER_BOT_KEY, which
    only Austin holds and sends when it passes on a message from Hunter. Both are the bot; only
    the second marks the call as one that may carry an owner decision (owner_key)."""
    bot_auth = request.headers.get("X-Bot-Auth")
    if bot_auth:
        s = get_settings()
        if _same_key(bot_auth, s.apex_owner_bot_key):
            return {"sub": "apex-telegram-bot", "type": "bot", "owner_key": True}
        if _same_key(bot_auth, s.apex_internal_key):
            return {"sub": "apex-telegram-bot", "type": "bot"}
    # Fall through to normal JWT auth
    return await get_current_user(request, credentials)


MORPHEUS = {"sub": "morpheus", "type": "morpheus"}


async def get_current_user_bot_or_morpheus(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security)
) -> dict:
    """get_current_user_or_bot, and also the Windows agent's own key (APEX_MORPHEUS_KEY, sent as
    X-Bot-Auth). Only the routes that name this dependency take that key: the readings and the
    agent's GPU hold. Everywhere else it is no key at all."""
    bot_auth = request.headers.get("X-Bot-Auth")
    if bot_auth and _same_key(bot_auth, get_settings().apex_morpheus_key):
        return dict(MORPHEUS)
    return await get_current_user_or_bot(request, credentials)
