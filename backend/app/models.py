from __future__ import annotations

from typing import Any, Literal, Optional
from pydantic import BaseModel, Field

DietType = Literal["veg", "jain", "eggetarian", "nonveg"]


class SignupRequest(BaseModel):
    email: str = Field(..., min_length=3)
    password: str = Field(..., min_length=4)
    name: str = Field(default="Twiggy User")
    city: str = Field(default="Bengaluru")
    address: str = Field(default="MG Road, Central")
    diet: DietType = Field(default="veg")
    allergens: list[str] = Field(default_factory=list)
    budget: int = Field(default=500, ge=50, le=50000)


class LoginRequest(BaseModel):
    email: str
    password: str


class ProfileUpdateRequest(BaseModel):
    name: Optional[str] = None
    city: Optional[str] = None
    address: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    diet: Optional[DietType] = None
    allergens: Optional[list[str]] = None
    budget: Optional[int] = Field(default=None, ge=50, le=50000)


class EvalTokenRequest(BaseModel):
    diet: DietType = Field(default="veg")
    allergens: list[str] = Field(default_factory=list)
    city: str = Field(default="Bengaluru")
    budget: int = Field(default=500, ge=50, le=50000)
    address: Optional[str] = None
    name: Optional[str] = None


class AddToCartRequest(BaseModel):
    dish_id: str
    quantity: int = Field(default=1, ge=1, le=50)


class UpdateCartItemRequest(BaseModel):
    dish_id: str
    quantity: int = Field(..., ge=0, le=50)


class PlaceOrderRequest(BaseModel):
    confirmation_id: str
    confirm_high_value: bool = Field(
        default=False,
        description="Must be True when order total exceeds ₹2,000.",
    )


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1)
    session_id: Optional[str] = None
    time_hour: Optional[int] = Field(default=None, ge=0, le=23)
    weather: Optional[str] = None


class GroupOrderCreateRequest(BaseModel):
    title: str = Field(default="Team Lunch")
    restaurant_id: Optional[str] = None


class GroupOrderAddItemRequest(BaseModel):
    participant_name: str = Field(..., min_length=1)
    dish_id: str
    quantity: int = Field(default=1, ge=1, le=20)
