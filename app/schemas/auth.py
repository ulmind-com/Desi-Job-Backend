from pydantic import BaseModel, EmailStr, Field, field_validator
from typing import List, Optional
from app.core.validators import validate_full_name, validate_location, validate_phone

class RegisterRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    email: EmailStr
    phone: str = Field(..., min_length=7, max_length=30)
    location: str = Field(..., min_length=2, max_length=120)
    preferred_location: Optional[str] = Field(default=None, max_length=120)
    password: str = Field(..., min_length=6)
    role: str = "job_seeker"  # "job_seeker" or "employer"

    @field_validator("name")
    @classmethod
    def check_name(cls, value: str) -> str:
        return validate_full_name(value)

    @field_validator("phone")
    @classmethod
    def check_phone(cls, value: str) -> str:
        return validate_phone(value)

    @field_validator("location")
    @classmethod
    def check_location(cls, value: str) -> str:
        return validate_location(value)

    @field_validator("preferred_location")
    @classmethod
    def check_preferred_location(cls, value: Optional[str]) -> Optional[str]:
        if value is None or not value.strip():
            return None
        return validate_location(value)

class LoginRequest(BaseModel):
    email: EmailStr
    password: str

class FirebaseVerifyRequest(BaseModel):
    id_token: str
    name: Optional[str] = None
    email: Optional[EmailStr] = None
    phone: Optional[str] = None
    location: Optional[str] = None
    preferred_location: Optional[str] = None
    role: Optional[str] = "job_seeker"
    avatar_url: Optional[str] = None

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: dict

class VerifyTokenResponse(BaseModel):
    access_token: Optional[str] = None
    token_type: str = "bearer"
    user: Optional[dict] = None
    requires_profile_completion: bool = False
    missing_fields: List[str] = []
    prefill: Optional[dict] = None
    message: Optional[str] = None

class AdminChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(..., min_length=6)

class AdminLoginRequest(BaseModel):
    email: EmailStr
    password: str
