from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator
from typing import List, Optional
from app.core.validators import validate_full_name, validate_location, validate_phone

class RegisterRequest(BaseModel):
    name: Optional[str] = Field(default=None, max_length=100)
    first_name: Optional[str] = Field(default=None, max_length=60)
    last_name: Optional[str] = Field(default=None, max_length=60)
    email: EmailStr
    phone: str = Field(..., min_length=7, max_length=30)
    location: str = Field(..., min_length=2, max_length=120)
    preferred_location: Optional[str] = Field(default=None, max_length=120)
    password: str = Field(..., min_length=6)
    role: str = ""  # Must be explicitly "job_seeker" or "employer"
    skills: Optional[List[str]] = None

    @field_validator("role")
    @classmethod
    def check_role(cls, value: str) -> str:
        clean = (value or "").strip()
        if clean not in ("job_seeker", "employer"):
            raise ValueError("Please select whether you are registering as a Job Seeker or Hiring Employer.")
        return clean

    @model_validator(mode="after")
    def sync_names(self) -> "RegisterRequest":
        fn = (self.first_name or "").strip()
        ln = (self.last_name or "").strip()
        combined = (self.name or "").strip() or f"{fn} {ln}".strip()
        validated = validate_full_name(combined)
        self.name = validated
        parts = validated.split(" ", 1)
        self.first_name = fn or parts[0]
        self.last_name = ln or (parts[1] if len(parts) > 1 else "")
        return self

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
    role: Optional[str] = None

    @field_validator("role")
    @classmethod
    def check_login_role(cls, value: Optional[str]) -> Optional[str]:
        if value is None or not str(value).strip():
            return None
        clean = str(value).strip()
        if clean not in ("job_seeker", "employer", "admin", "super_admin"):
            raise ValueError("Invalid login role selection.")
        return clean

class FirebaseVerifyRequest(BaseModel):
    id_token: str
    name: Optional[str] = None
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    email: Optional[EmailStr] = None
    phone: Optional[str] = None
    location: Optional[str] = None
    preferred_location: Optional[str] = None
    role: Optional[str] = None
    avatar_url: Optional[str] = None
    skills: Optional[List[str]] = None


class SwitchRoleRequest(BaseModel):
    role: str

    @field_validator("role")
    @classmethod
    def check_switch_role(cls, value: str) -> str:
        clean = (value or "").strip()
        if clean not in ("job_seeker", "employer"):
            raise ValueError("Role must be job_seeker or employer.")
        return clean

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
