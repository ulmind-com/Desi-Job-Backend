from pydantic import BaseModel
from typing import Optional
from datetime import datetime

class CategoryBase(BaseModel):
    name: str
    slug: str = ""
    icon: Optional[str] = "Briefcase"
    visual_style_key: Optional[str] = None
    photo: Optional[str] = None
    description: Optional[str] = None
    is_active: bool = True
    display_order: int = 0

class CategoryCreate(CategoryBase):
    pass

class CategoryUpdate(BaseModel):
    name: Optional[str] = None
    slug: Optional[str] = None
    icon: Optional[str] = None
    visual_style_key: Optional[str] = None
    photo: Optional[str] = None
    description: Optional[str] = None
    is_active: Optional[bool] = None
    display_order: Optional[int] = None
    aliases: Optional[list[str]] = None

class CategoryOut(CategoryBase):
    id: str
    jobs_count: int = 0
    created_at: datetime
    updated_at: datetime
