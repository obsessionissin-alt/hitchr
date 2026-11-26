"""Legacy campus endpoints (users, route posts, join requests, rides, feed).

FROZEN ("Planned trips"). Moved verbatim from server.py in M0. These endpoints are
unauthenticated and are only mounted when settings.enable_legacy_api is true.
"""
import logging
import re
from typing import List, Optional

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Query

from app.clock import now
from app.db import db
from app.events import record_event
from app.legacy.models import (
    ContributionRequest,
    ContributionStatus,
    JoinRequest,
    JoinRequestCreate,
    JoinRequestStatus,
    RideInstance,
    RideStatus,
    RoutePost,
    RoutePostCreate,
    User,
    UserCreate,
    UserFcmTokenUpdate,
    calculate_suggested_contribution,
)
from app.realtime import notification_hub, send_push_notification

logger = logging.getLogger(__name__)
router = APIRouter()

# ===== USER ROUTES =====

@router.post("/users", response_model=User)
async def create_user(user_data: UserCreate):
    # Check if user already exists by email OR by name+college
    existing_user = None
    
    # First try email (if provided)
    if user_data.email:
        existing_user = await db.users.find_one({"email": user_data.email})
    
    # If no email match, try name+college (case-insensitive for robustness)
    if not existing_user:
        existing_user = await db.users.find_one({
            "name": {"$regex": f"^{re.escape(user_data.name)}$", "$options": "i"},
            "college": {"$regex": f"^{re.escape(user_data.college)}$", "$options": "i"}
        })
    
    if existing_user:
        logger.info(f"Returning existing user: {existing_user['id']} ({existing_user['name']})")
        return User(**existing_user)
    
    # Create new user
    user = User(
        **user_data.dict(),
        campus_verified=True,
        badges=["New Member", "Campus Verified"]
    )
    logger.info(f"Creating new user: {user.id} ({user.name})")
    await db.users.insert_one(user.dict())
    return user

@router.get("/users/{user_id}", response_model=User)
async def get_user(user_id: str):
    user_data = await db.users.find_one({"id": user_id})
    if not user_data:
        raise HTTPException(status_code=404, detail="User not found")
    return User(**user_data)


@router.post("/users/{user_id}/fcm-token")
async def update_user_fcm_token(user_id: str, token_data: UserFcmTokenUpdate):
    result = await db.users.update_one(
        {"id": user_id},
        {
            "$set": {
                "fcm_token": token_data.token,
                "fcm_updated_at": now(),
            }
        },
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="User not found")
    return {"ok": True}

@router.patch("/users/{user_id}/role")
async def toggle_user_role(user_id: str, role: str):
    if role not in ["rider", "pilot"]:
        raise HTTPException(status_code=400, detail="Invalid role")
    
    result = await db.users.update_one(
        {"id": user_id},
        {"$set": {"role": role}}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="User not found")
    
    return {"role": role}

# ===== ROUTE POST (PILOT) =====

@router.post("/routes", response_model=RoutePost)
async def create_route_post(route_data: RoutePostCreate):
    route = RoutePost(
        **route_data.dict(),
        total_seats=route_data.seats_available
    )
    await db.route_posts.insert_one(route.dict())
    return route

@router.get("/routes", response_model=List[RoutePost])
async def get_route_posts(
    status: Optional[RideStatus] = Query(None),
    destination: Optional[str] = Query(None),
    limit: int = Query(50, le=100)
):
    query = {}
    
    if status:
        query["status"] = status
    else:
        # By default, only show posted routes (not completed)
        query["status"] = {"$in": [RideStatus.POSTED, RideStatus.WAITING, RideStatus.ACTIVE]}
    
    if destination:
        # Simple destination search
        query["$or"] = [
            {"to_point.name": {"$regex": destination, "$options": "i"}},
            {"to_point.address": {"$regex": destination, "$options": "i"}}
        ]
    
    routes = await db.route_posts.find(query).sort("created_at", -1).limit(limit).to_list(limit)
    return [RoutePost(**route) for route in routes]

@router.get("/routes/{route_id}", response_model=RoutePost)
async def get_route_post(route_id: str):
    route_data = await db.route_posts.find_one({"id": route_id})
    if not route_data:
        raise HTTPException(status_code=404, detail="Route not found")
    return RoutePost(**route_data)

@router.get("/routes/pilot/{pilot_id}", response_model=List[RoutePost])
async def get_pilot_routes(pilot_id: str):
    routes = await db.route_posts.find({"pilot_id": pilot_id}).sort("created_at", -1).to_list(100)
    return [RoutePost(**route) for route in routes]

@router.patch("/routes/{route_id}/status")
async def update_route_status(route_id: str, status: RideStatus):
    await db.route_posts.update_one(
        {"id": route_id},
        {"$set": {"status": status}}
    )
    route_data = await db.route_posts.find_one({"id": route_id})
    return RoutePost(**route_data)

# ===== JOIN REQUESTS =====

@router.post("/join-requests", response_model=JoinRequest)
async def create_join_request(request_data: JoinRequestCreate):
    # Check if route exists and has seats
    route_data = await db.route_posts.find_one({"id": request_data.route_id})
    if not route_data:
        raise HTTPException(status_code=404, detail="Route not found")
    
    route = RoutePost(**route_data)
    if route.seats_available <= 0:
        raise HTTPException(status_code=400, detail="No seats available")
    
    # Check if already requested
    existing_request = await db.join_requests.find_one({
        "route_id": request_data.route_id,
        "rider_id": request_data.rider_id,
        "status": {"$in": [JoinRequestStatus.PENDING, JoinRequestStatus.ACCEPTED]}
    })
    
    if existing_request:
        return JoinRequest(**existing_request)
    
    # Create join request
    join_request = JoinRequest(**request_data.dict())
    await db.join_requests.insert_one(join_request.dict())
    await notification_hub.send_user(
        route.pilot_id,
        {
            "type": "join_request",
            "route_id": join_request.route_id,
            "request_id": join_request.id,
            "rider_id": join_request.rider_id,
            "requested_at": join_request.requested_at.isoformat(),
        },
    )
    return join_request

@router.get("/join-requests/route/{route_id}", response_model=List[JoinRequest])
async def get_route_join_requests(route_id: str, status: Optional[JoinRequestStatus] = Query(None)):
    query = {"route_id": route_id}
    if status:
        query["status"] = status
    
    requests = await db.join_requests.find(query).sort("requested_at", -1).to_list(100)
    return [JoinRequest(**req) for req in requests]

@router.get("/join-requests/rider/{rider_id}", response_model=List[JoinRequest])
async def get_rider_join_requests(rider_id: str):
    requests = await db.join_requests.find({"rider_id": rider_id}).sort("requested_at", -1).to_list(100)
    return [JoinRequest(**req) for req in requests]

@router.patch("/join-requests/{request_id}/respond")
async def respond_to_join_request(request_id: str, action: str):
    if action not in ["accept", "decline"]:
        raise HTTPException(status_code=400, detail="Invalid action")
    
    request_data = await db.join_requests.find_one({"id": request_id})
    if not request_data:
        raise HTTPException(status_code=404, detail="Request not found")
    
    join_request = JoinRequest(**request_data)
    
    if action == "accept":
        # Update request status
        await db.join_requests.update_one(
            {"id": request_id},
            {"$set": {"status": JoinRequestStatus.ACCEPTED, "responded_at": now()}}
        )
        
        # Update route seats and add rider
        route_data = await db.route_posts.find_one({"id": join_request.route_id})
        route = RoutePost(**route_data)
        
        await db.route_posts.update_one(
            {"id": join_request.route_id},
            {
                "$set": {"seats_available": route.seats_available - 1},
                "$push": {"active_riders": join_request.rider_id}
            }
        )
        
        # Create ride instance
        ride_instance = RideInstance(
            route_id=join_request.route_id,
            pilot_id=route.pilot_id,
            pilot_name=route.pilot_name,
            rider_id=join_request.rider_id,
            rider_name=join_request.rider_name,
            pickup=join_request.pickup,
            dropoff=join_request.dropoff,
            pilot_destination=route.to_point,
            shared_distance_km=route.distance_km * 0.6,  # Demo: 60% overlap
            suggested_contribution=calculate_suggested_contribution(route.distance_km * 0.6)
        )
        await db.ride_instances.insert_one(ride_instance.dict())
        await record_event("ride.created", actor_id=route.pilot_id, entity="ride", entity_id=ride_instance.id,
                           data={"route_id": join_request.route_id, "rider_id": join_request.rider_id})
        logger.info(f"Ride created: {ride_instance.id} (pilot={route.pilot_name}, rider={join_request.rider_name})")
        await notification_hub.send_user(
            join_request.rider_id,
            {
                "type": "join_request_accepted",
                "ride_id": ride_instance.id,
                "route_id": join_request.route_id,
                "request_id": request_id,
            },
        )
        await send_push_notification(
            join_request.rider_id,
            "You're in",
            f"{route.pilot_name} accepted your request.",
            {"ride_id": ride_instance.id, "event": "join_request_accepted"},
        )
        
        # Return the request + ride_id so the app can navigate to the ride
        updated_request = await db.join_requests.find_one({"id": request_id})
        result = JoinRequest(**updated_request).dict()
        result["ride_id"] = ride_instance.id
        return result

    else:  # decline
        await db.join_requests.update_one(
            {"id": request_id},
            {"$set": {"status": JoinRequestStatus.DECLINED, "responded_at": now()}}
        )
    
    updated_request = await db.join_requests.find_one({"id": request_id})
    return JoinRequest(**updated_request)

# ===== RIDE INSTANCES =====

@router.get("/rides/rider/{rider_id}", response_model=List[RideInstance])
async def get_rider_rides(rider_id: str):
    rides = await db.ride_instances.find({"rider_id": rider_id}).sort("created_at", -1).to_list(100)
    return [RideInstance(**ride) for ride in rides]

@router.get("/rides/pilot/{pilot_id}", response_model=List[RideInstance])
async def get_pilot_rides(pilot_id: str):
    rides = await db.ride_instances.find({"pilot_id": pilot_id}).sort("created_at", -1).to_list(100)
    return [RideInstance(**ride) for ride in rides]

@router.get("/rides/{ride_id}", response_model=RideInstance)
async def get_ride_instance(ride_id: str):
    ride_data = await db.ride_instances.find_one({"id": ride_id})
    if not ride_data:
        raise HTTPException(status_code=404, detail="Ride not found")
    return RideInstance(**ride_data)

@router.patch("/rides/{ride_id}/start")
async def start_ride(ride_id: str):
    await db.ride_instances.update_one(
        {"id": ride_id},
        {"$set": {"status": RideStatus.ACTIVE, "started_at": now()}}
    )
    await record_event("ride.started", entity="ride", entity_id=ride_id)
    
    ride_data = await db.ride_instances.find_one({"id": ride_id})
    if ride_data:
        await notification_hub.send_user(
            ride_data["rider_id"],
            {
                "type": "ride_started",
                "ride_id": ride_id,
            },
        )
        await send_push_notification(
            ride_data["rider_id"],
            "Ride started",
            "Your pilot has started the journey. Head to pickup.",
            {"ride_id": ride_id, "event": "ride_started"},
        )
    return RideInstance(**ride_data)

@router.patch("/rides/{ride_id}/complete")
async def complete_ride(ride_id: str):
    await db.ride_instances.update_one(
        {"id": ride_id},
        {"$set": {"status": RideStatus.COMPLETED, "completed_at": now()}}
    )
    await record_event("ride.completed", entity="ride", entity_id=ride_id)
    
    ride_data = await db.ride_instances.find_one({"id": ride_id})
    return RideInstance(**ride_data)

# ===== CONTRIBUTION & PAYMENT =====

@router.post("/contributions")
async def submit_contribution(contribution: ContributionRequest):
    ride_data = await db.ride_instances.find_one({"id": contribution.ride_id})
    if not ride_data:
        raise HTTPException(status_code=404, detail="Ride not found")
    
    # Update ride with contribution
    if contribution.amount == 0:
        status = ContributionStatus.WAIVED
    else:
        status = ContributionStatus.PAID
        # Store payment record (deterministic for testing — no random failures)
        payment_record = {
            "transaction_id": f"HTR{ObjectId()}",
            "ride_id": contribution.ride_id,
            "rider_id": contribution.rider_id,
            "amount": contribution.amount,
            "payment_method": contribution.payment_method,
            "status": "success",
            "created_at": now()
        }
        await db.payments.insert_one(payment_record)
    
    await db.ride_instances.update_one(
        {"id": contribution.ride_id},
        {
            "$set": {
                "contribution_status": status,
                "actual_contribution": contribution.amount
            }
        }
    )
    
    await record_event("ride.contribution", actor_id=contribution.rider_id, entity="ride", entity_id=contribution.ride_id,
                       data={"amount": contribution.amount, "status": status})
    updated_ride = await db.ride_instances.find_one({"id": contribution.ride_id})
    return RideInstance(**updated_ride)

# ===== COMMUNITY ROUTES =====
@router.get("/communities")
async def get_communities():
    # Exclude Mongo _id (ObjectId) to keep responses JSON-serializable
    communities = await db.communities.find({}, {"_id": 0}).to_list(100)
    return communities

@router.get("/communities/{community_id}/memories")
async def get_community_memories(community_id: str):
    memories = await db.memories.find({"community_id": community_id}, {"_id": 0}).sort("created_at", -1).to_list(100)
    return memories

@router.get("/communities/{community_id}/planned-trips")
async def get_community_planned_trips(community_id: str):
    trips = await db.planned_trips.find({"community_id": community_id}, {"_id": 0}).sort("created_at", -1).to_list(100)
    return trips

# ===== PLANNED TRIPS =====
@router.post("/planned-trips")
async def create_planned_trip(data: dict):
    data["id"] = str(ObjectId())
    data["created_at"] = now()
    await db.planned_trips.insert_one(data)
    return data

@router.get("/planned-trips")
async def get_planned_trips():
    trips = await db.planned_trips.find({}, {"_id": 0}).sort("created_at", -1).to_list(100)
    return trips

# ===== MEMORIES =====
@router.post("/memories")
async def create_memory(data: dict):
    data["id"] = str(ObjectId())
    data["created_at"] = now()
    await db.memories.insert_one(data)
    return data

@router.get("/memories")
async def get_memories():
    memories = await db.memories.find({}, {"_id": 0}).sort("created_at", -1).to_list(100)
    return memories
