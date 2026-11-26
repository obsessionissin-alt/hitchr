"""Legacy campus models (RoutePost / JoinRequest / RideInstance).

FROZEN: these back the "Planned trips" flow. Do not extend; the interception
system gets its own models.
"""
import math
import random
import string
from datetime import datetime
from enum import Enum
from typing import List, Optional

from bson import ObjectId
from pydantic import BaseModel, Field

from app.clock import now

EARTH_RADIUS_KM = 6371.0

# ============= ENUMS =============

class RideStatus(str, Enum):
    POSTED = "posted"  # Pilot posted, accepting requests
    WAITING = "waiting"  # Rider accepted, waiting for pickup
    ACTIVE = "active"  # Ride in progress
    COMPLETED = "completed"  # Ride finished

class JoinRequestStatus(str, Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    DECLINED = "declined"

class ContributionStatus(str, Enum):
    PENDING = "pending"
    PAID = "paid"
    WAIVED = "waived"

# ============= MODELS =============

class User(BaseModel):
    id: str = Field(default_factory=lambda: str(ObjectId()))
    name: str
    college: str
    email: Optional[str] = None
    invite_code: Optional[str] = None
    campus_verified: bool = True
    role: str = "rider"  # rider or pilot
    avatar: Optional[str] = None
    badges: List[str] = Field(default_factory=list)
    trust_score: int = 100
    fcm_token: Optional[str] = None
    fcm_updated_at: Optional[datetime] = None
    created_at: datetime = Field(default_factory=now)

class UserCreate(BaseModel):
    name: str
    college: str
    email: Optional[str] = None
    invite_code: Optional[str] = None

class UserFcmTokenUpdate(BaseModel):
    token: str

class Waypoint(BaseModel):
    lat: float
    lng: float
    address: str
    name: str

class RoutePost(BaseModel):
    id: str = Field(default_factory=lambda: str(ObjectId()))
    pilot_id: str
    pilot_name: str
    pilot_college: str
    from_point: Waypoint
    to_point: Waypoint
    departure_time: datetime
    time_window_mins: int = 15  # Leaving in 15-30 mins
    seats_available: int
    total_seats: int
    distance_km: float
    duration_mins: int
    note: Optional[str] = None
    status: RideStatus = RideStatus.POSTED
    active_riders: List[str] = Field(default_factory=list)  # User IDs
    created_at: datetime = Field(default_factory=now)

class RoutePostCreate(BaseModel):
    pilot_id: str
    pilot_name: str
    pilot_college: str
    from_point: Waypoint
    to_point: Waypoint
    departure_time: datetime
    time_window_mins: int = 15
    seats_available: int
    distance_km: float
    duration_mins: int
    note: Optional[str] = None

class JoinRequest(BaseModel):
    id: str = Field(default_factory=lambda: str(ObjectId()))
    route_id: str
    rider_id: str
    rider_name: str
    rider_college: str
    pickup: Waypoint
    dropoff: Waypoint
    status: JoinRequestStatus = JoinRequestStatus.PENDING
    requested_at: datetime = Field(default_factory=now)
    responded_at: Optional[datetime] = None

class JoinRequestCreate(BaseModel):
    route_id: str
    rider_id: str
    rider_name: str
    rider_college: str
    pickup: Waypoint
    dropoff: Waypoint

class RideInstance(BaseModel):
    id: str = Field(default_factory=lambda: str(ObjectId()))
    route_id: str
    pilot_id: str
    pilot_name: str
    rider_id: str
    rider_name: str
    pickup: Waypoint
    dropoff: Waypoint
    pilot_destination: Waypoint
    status: RideStatus = RideStatus.WAITING
    shared_distance_km: float
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    contribution_status: ContributionStatus = ContributionStatus.PENDING
    suggested_contribution: float = 0
    actual_contribution: float = 0
    created_at: datetime = Field(default_factory=now)

class CompleteRideRequest(BaseModel):
    rider_id: str
    shared_distance_km: float

class ContributionRequest(BaseModel):
    ride_id: str
    rider_id: str
    amount: float
    payment_method: Optional[str] = None

# ============= HELPER FUNCTIONS =============

def generate_invite_code() -> str:
    return ''.join(random.choices(string.ascii_uppercase + string.digits, k=6))

def calculate_suggested_contribution(distance_km: float) -> float:
    return round(distance_km * 5)


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Haversine distance in km."""
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return EARTH_RADIUS_KM * c


def _bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial bearing from point 1 to point 2 in degrees [0, 360)."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dlon = math.radians(lon2 - lon1)
    y = math.sin(dlon) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlon)
    theta = math.atan2(y, x)
    return (math.degrees(theta) + 360) % 360


def _angle_diff_deg(a: float, b: float) -> float:
    """Smallest angle between two bearings in degrees."""
    d = abs(a - b) % 360
    return min(d, 360 - d)

