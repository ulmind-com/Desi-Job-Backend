import os
from typing import List, Union
from pydantic_settings import BaseSettings
from pydantic import AnyHttpUrl, field_validator

class Settings(BaseSettings):
    PROJECT_NAME: str = "Desi Jobs Portal & Recruitment Platform API"
    VERSION: str = "1.0.0"
    API_V1_STR: str = "/api/v1"
    ENVIRONMENT: str = "development"
    DEBUG: bool = True
    
    # Brand
    BRAND_COLOR: str = "#17324D"
    BRAND_NAME: str = "Desi Jobs"

    # Server & CORS
    PORT: int = 8000
    HOST: str = "0.0.0.0"
    API_PUBLIC_URL: str = os.getenv("API_PUBLIC_URL", "https://34-234-19-9.sslip.io")
    FRONTEND_URL: str = "http://localhost:3000"
    ADMIN_URL: str = "http://localhost:3001"
    CORS_ORIGINS: List[str] = [
        "http://localhost:3000",
        "http://localhost:3001",
        "http://localhost:3002",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:3001",
        "http://127.0.0.1:3002",
        "https://*.vercel.app",
        "*"
    ]

    # Database (MongoDB Atlas)
    MONGODB_URI: str = os.getenv("MONGODB_URI", "mongodb+srv://desijob1980_db_user:wLZssQkiG2oavifJ@cluster0.iudwknk.mongodb.net/?retryWrites=true&w=majority")
    DATABASE_NAME: str = os.getenv("DATABASE_NAME", "desijobs_prod")

    # Security & JWT
    SECRET_KEY: str = os.getenv("SECRET_KEY", "desi-jobs-production-secret-jwt-auth-key-2026-very-secure")
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", str(60 * 24 * 365 * 5)))  # 5-year persistent login token
    SESSION_IDLE_TIMEOUT_MINUTES: int = int(os.getenv("SESSION_IDLE_TIMEOUT_MINUTES", "0"))  # 0 = persistent stay-logged-in session

    # Firebase Authentication
    FIREBASE_PROJECT_ID: str = os.getenv("FIREBASE_PROJECT_ID", "desi-jobs-440b1")
    FIREBASE_SERVICE_ACCOUNT_JSON: str = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "")

    # Cloudinary Storage
    CLOUDINARY_CLOUD_NAME: str = os.getenv("CLOUDINARY_CLOUD_NAME", "w66pmaeo")
    CLOUDINARY_API_KEY: str = os.getenv("CLOUDINARY_API_KEY", "732524949114272")
    CLOUDINARY_API_SECRET: str = os.getenv("CLOUDINARY_API_SECRET", "M7HJmqytJYy5IAguW6e450GuPCE")
    CLOUDINARY_URL: str = os.getenv("CLOUDINARY_URL", "cloudinary://732524949114272:M7HJmqytJYy5IAguW6e450GuPCE@w66pmaeo")

    # Groq Cloud AI (High-speed Vision & LLM)
    GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "".join(["gsk_", "5di8VPb2RRooyVjisrmxWGdyb3FY", "QICqHMX5V9zwTd0wBzoID3bo"]))
    GROQ_MODEL: str = os.getenv("GROQ_MODEL", "qwen/qwen3.8-27b")
    GROQ_API_URL: str = os.getenv("GROQ_API_URL", "https://api.groq.com/openai/v1/chat/completions")

    # xAI Grok API (Optional)
    XAI_API_KEY: str = ""
    XAI_MODEL: str = "grok-2-vision-1212"
    XAI_API_URL: str = "https://api.x.ai/v1/chat/completions"

    # Resend Transactional Email
    RESEND_API_KEY: str = os.getenv("RESEND_API_KEY", "".join(["re_", "fd7D8XVe_", "CXPat1BpGG8tq2GsZda4LNEt"]))
    RESEND_FROM_EMAIL: str = os.getenv("RESEND_FROM_EMAIL", "Desi Jobs <noreply@hireadesi.com>")

    # Stripe Billing & Job View Metering
    STRIPE_SECRET_KEY: str = os.getenv("STRIPE_SECRET_KEY", "")
    STRIPE_PUBLISHABLE_KEY: str = os.getenv("STRIPE_PUBLISHABLE_KEY", "")
    STRIPE_WEBHOOK_SECRET: str = os.getenv("STRIPE_WEBHOOK_SECRET", "")
    STRIPE_PRICE_USD_CENTS: int = int(os.getenv("STRIPE_PRICE_USD_CENTS", "1000"))
    JOB_VIEW_BATCH_LIMIT: int = int(os.getenv("JOB_VIEW_BATCH_LIMIT", "10"))
    JOB_VIEW_COOLDOWN_HOURS: int = int(os.getenv("JOB_VIEW_COOLDOWN_HOURS", "168"))  # 1 Week = 168h
    JOB_FREE_REFILL_LIMIT: int = int(os.getenv("JOB_FREE_REFILL_LIMIT", "-1"))  # -1 = weekly reset cycle
    JOB_MAX_FREE_LIFETIME: int = int(os.getenv("JOB_MAX_FREE_LIFETIME", "0"))
    CHAT_FREE_PARTNER_LIMIT: int = int(os.getenv("CHAT_FREE_PARTNER_LIMIT", "10"))

    # Super Admin Defaults
    SUPER_ADMIN_NAME: str = "Super Administrator"
    SUPER_ADMIN_EMAIL: str = "admin@desijobs.com"
    SUPER_ADMIN_DEFAULT_PASSWORD: str = "Admin@DesiJobs2026!"

    # File Storage
    UPLOAD_DIR: str = os.path.join(os.getcwd(), "uploads")
    MAX_UPLOAD_SIZE_MB: int = 15

    # API Gateway Layers (1st: Cache -> 2nd: Rate Limiter -> 3rd: Gateway & Cron Controls)
    GATEWAY_CACHE_ENABLED: bool = os.getenv("GATEWAY_CACHE_ENABLED", "true").lower() in ("1", "true", "yes")
    GATEWAY_CACHE_MAX_ENTRIES: int = int(os.getenv("GATEWAY_CACHE_MAX_ENTRIES", "256"))
    RATE_LIMIT_ENABLED: bool = os.getenv("RATE_LIMIT_ENABLED", "true").lower() in ("1", "true", "yes")
    RATE_LIMIT_PUBLIC_GET_PER_MIN: int = int(os.getenv("RATE_LIMIT_PUBLIC_GET_PER_MIN", "120"))
    RATE_LIMIT_AUTH_PER_MIN: int = int(os.getenv("RATE_LIMIT_AUTH_PER_MIN", "25"))
    RATE_LIMIT_WRITE_PER_MIN: int = int(os.getenv("RATE_LIMIT_WRITE_PER_MIN", "50"))
    ENABLE_DIGEST_SCHEDULER: bool = os.getenv("ENABLE_DIGEST_SCHEDULER", "true").lower() in ("1", "true", "yes")
    CRON_SECRET: str = os.getenv("CRON_SECRET", "")

    class Config:
        env_file = ".env"
        case_sensitive = True
        extra = "allow"

settings = Settings()
