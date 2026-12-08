from typing import Optional
from pydantic import BaseModel, Field


class UserProfile(BaseModel):
    id: str = Field(..., description="Google OAuth subject/user ID")
    email: str = Field(..., description="Google account email")
    name: str = Field(..., description="Display name")
    picture: Optional[str] = Field(default=None, description="Avatar URL")
    verified_email: bool = Field(default=False, description="Whether Google verified the email")


class OAuthLoginUrlResponse(BaseModel):
    authorization_url: str = Field(..., description="Central Auth Proxy PKCE login URL")
    state: str = Field(..., description="CSRF state token stored in server session")


class TokenRefreshResponse(BaseModel):
    ok: bool = True
    expires_in: int = Field(..., ge=0, description="New access token TTL in seconds")
    refreshed_at: float = Field(..., description="Unix timestamp when the token was refreshed")
    message: str = "Access token refreshed via Central Auth Proxy"


class LogoutResponse(BaseModel):
    ok: bool = True
    message: str = "Signed out successfully"
