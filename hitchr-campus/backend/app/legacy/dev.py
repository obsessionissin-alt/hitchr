"""Dev-only endpoints: debug views, database reset, seed data.

Only mounted when settings.enable_dev_endpoints is true (never in prod).
"""
import logging
from datetime import timedelta

from bson import ObjectId
from fastapi import APIRouter

from app.clock import now as clock_now
from app.db import db
from app.legacy.models import RideStatus, RoutePost, User, Waypoint

logger = logging.getLogger(__name__)
router = APIRouter()

# ===== DEBUG ENDPOINTS =====

@router.get("/debug/route/{route_id}")
async def debug_route(route_id: str):
    """Debug endpoint: shows a route, its pilot, and all join requests in one response."""
    route = await db.route_posts.find_one({"id": route_id}, {"_id": 0})
    if not route:
        return {"error": "Route not found", "route_id": route_id}

    requests = await db.join_requests.find({"route_id": route_id}, {"_id": 0}).to_list(100)
    rides = await db.ride_instances.find({"route_id": route_id}, {"_id": 0}).to_list(100)

    return {
        "route": route,
        "pilot_id": route.get("pilot_id"),
        "total_join_requests": len(requests),
        "join_requests": requests,
        "total_ride_instances": len(rides),
        "ride_instances": rides,
    }


@router.get("/debug/user/{user_id}")
async def debug_user(user_id: str):
    """Debug endpoint: shows a user, their routes, requests, and rides."""
    user = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not user:
        return {"error": "User not found", "user_id": user_id}

    routes = await db.route_posts.find({"pilot_id": user_id}, {"_id": 0}).to_list(100)
    join_requests_made = await db.join_requests.find({"rider_id": user_id}, {"_id": 0}).to_list(100)
    rides_as_pilot = await db.ride_instances.find({"pilot_id": user_id}, {"_id": 0}).to_list(100)
    rides_as_rider = await db.ride_instances.find({"rider_id": user_id}, {"_id": 0}).to_list(100)

    # Count pending requests on their routes
    pending_inbox = 0
    for route in routes:
        cnt = await db.join_requests.count_documents({"route_id": route["id"], "status": "pending"})
        pending_inbox += cnt

    return {
        "user": user,
        "routes_created": len(routes),
        "pending_inbox_requests": pending_inbox,
        "join_requests_made": len(join_requests_made),
        "rides_as_pilot": len(rides_as_pilot),
        "rides_as_rider": len(rides_as_rider),
    }


@router.get("/debug/overview")
async def debug_overview():
    """Debug endpoint: high-level stats for all collections — useful for smoke tests."""
    return {
        "users": await db.users.count_documents({}),
        "routes": await db.route_posts.count_documents({}),
        "join_requests": await db.join_requests.count_documents({}),
        "ride_instances": await db.ride_instances.count_documents({}),
        "communities": await db.communities.count_documents({}),
        "memories": await db.memories.count_documents({}),
        "planned_trips": await db.planned_trips.count_documents({}),
        "live_sessions": await db.live_sessions.count_documents({}),
        "intercept_requests": await db.intercept_requests.count_documents({}),
    }


# ===== SEED DATA =====

@router.post("/reset-database")
async def reset_database():
    """DANGER: Completely wipes all data. Use for testing only."""
    await db.users.delete_many({})
    await db.route_posts.delete_many({})
    await db.join_requests.delete_many({})
    await db.ride_instances.delete_many({})
    await db.communities.delete_many({})
    await db.memories.delete_many({})
    await db.planned_trips.delete_many({})
    await db.payments.delete_many({})
    await db.live_sessions.delete_many({})
    await db.intercept_requests.delete_many({})
    await db.events.delete_many({})
    await db.otp_challenges.delete_many({})

    return {
        "message": "Database completely reset. All collections empty.",
        "warning": "You need to run /seed-campus to add test data"
    }


@router.post("/seed-campus")
async def seed_campus_data():
    # Clear existing data
    await db.route_posts.delete_many({})
    await db.users.delete_many({})
    await db.join_requests.delete_many({})
    await db.ride_instances.delete_many({})
    await db.communities.delete_many({})
    await db.memories.delete_many({})
    await db.planned_trips.delete_many({})
    
    # Create sample users
    users = [
        User(
            name="Priya Sharma",
            college="Delhi University",
            email="priya@du.ac.in",
            campus_verified=True,
            role="pilot",
            badges=["Campus Verified", "Top Pilot", "5+ Rides"]
        ),
        User(
            name="Rohan Kapoor",
            college="BITS Pilani",
            email="rohan@bits.ac.in",
            campus_verified=True,
            role="pilot",
            badges=["Campus Verified", "Friendly", "New Pilot"]
        ),
        User(
            name="Aditi Menon",
            college="IIT Bombay",
            email="aditi@iitb.ac.in",
            campus_verified=True,
            role="rider",
            badges=["Campus Verified", "Great Co-rider"]
        )
    ]
    
    for user in users:
        await db.users.insert_one(user.dict())
    
    # Create sample route posts (Live Now)
    now = clock_now()
    routes = [
        RoutePost(
            pilot_id=users[0].id,
            pilot_name=users[0].name,
            pilot_college=users[0].college,
            from_point=Waypoint(lat=28.6901, lng=77.2197, address="North Campus", name="Main Gate"),
            to_point=Waypoint(lat=28.6139, lng=77.2090, address="Connaught Place", name="CP Metro"),
            departure_time=now + timedelta(minutes=10),
            time_window_mins=15,
            seats_available=3,
            total_seats=3,
            distance_km=8.5,
            duration_mins=25,
            note="Going for class at CP. Happy to share!",
            status=RideStatus.POSTED
        ),
        RoutePost(
            pilot_id=users[1].id,
            pilot_name=users[1].name,
            pilot_college=users[1].college,
            from_point=Waypoint(lat=28.3636, lng=75.5861, address="BITS Campus", name="Campus Gate"),
            to_point=Waypoint(lat=28.3670, lng=75.5967, address="Pilani Station", name="Railway Station"),
            departure_time=now + timedelta(minutes=5),
            time_window_mins=10,
            seats_available=2,
            total_seats=2,
            distance_km=3.2,
            duration_mins=10,
            note="Quick trip to station!",
            status=RideStatus.POSTED
        )
    ]
    
    for route in routes:
        await db.route_posts.insert_one(route.dict())
    
    # Create communities
    communities = [
        {
            "id": str(ObjectId()),
            "name": "Delhi NCR Campus Riders",
            "description": "Daily commuters across Delhi colleges",
            "member_count": 847,
            "created_at": clock_now()
        },
        {
            "id": str(ObjectId()),
            "name": "Weekend Travelers",
            "description": "Plan trips together on weekends",
            "member_count": 523,
            "created_at": clock_now()
        },
        {
            "id": str(ObjectId()),
            "name": "Late Night Campus",
            "description": "Late night safety rides",
            "member_count": 312,
            "created_at": clock_now()
        }
    ]
    
    for community in communities:
        await db.communities.insert_one(community)
    
    # Create planned trips
    planned_trips = [
        {
            "id": str(ObjectId()),
            "user_id": users[0].id,
            "user_name": users[0].name,
            "user_college": users[0].college,
            "from_point": {"lat": 28.7041, "lng": 77.1025, "address": "GTB Nagar", "name": "GTB Nagar"},
            "to_point": {"lat": 28.4089, "lng": 77.3178, "address": "Noida", "name": "Noida Sector 15"},
            "planned_date": (now + timedelta(days=2)).isoformat(),
            "seats_needed": 2,
            "description": "Looking for co-travelers to Noida this Saturday",
            "community_id": communities[0]["id"],
            "created_at": clock_now()
        },
        {
            "id": str(ObjectId()),
            "user_id": users[2].id,
            "user_name": users[2].name,
            "user_college": users[2].college,
            "from_point": {"lat": 19.0760, "lng": 72.8777, "address": "Mumbai", "name": "IIT Bombay"},
            "to_point": {"lat": 18.5204, "lng": 73.8567, "address": "Pune", "name": "Pune"},
            "planned_date": (now + timedelta(days=3)).isoformat(),
            "seats_needed": 3,
            "description": "Weekend trip to Pune, split fuel costs",
            "community_id": communities[1]["id"],
            "created_at": clock_now()
        }
    ]
    
    for trip in planned_trips:
        await db.planned_trips.insert_one(trip)
    
    # Create memories
    memories = [
        {
            "id": str(ObjectId()),
            "user_id": users[0].id,
            "user_name": users[0].name,
            "user_college": users[0].college,
            "from_point": {"lat": 28.6901, "lng": 77.2197, "address": "North Campus", "name": "North Campus"},
            "to_point": {"lat": 28.6139, "lng": 77.2090, "address": "CP", "name": "Connaught Place"},
            "story": "Amazing ride with fellow students. We talked about exams and shared music. Made new friends!",
            "tags": ["safe", "fun", "friendly"],
            "distance_km": 8.5,
            "community_id": communities[0]["id"],
            "created_at": (now - timedelta(days=2))
        },
        {
            "id": str(ObjectId()),
            "user_id": users[1].id,
            "user_name": users[1].name,
            "user_college": users[1].college,
            "from_point": {"lat": 28.3636, "lng": 75.5861, "address": "BITS Campus", "name": "Campus"},
            "to_point": {"lat": 28.3670, "lng": 75.5967, "address": "Pilani", "name": "Railway Station"},
            "story": "Quick ride to catch my train. Grateful for the campus community!",
            "tags": ["helpful", "quick"],
            "distance_km": 3.2,
            "community_id": communities[0]["id"],
            "created_at": (now - timedelta(days=5))
        },
        {
            "id": str(ObjectId()),
            "user_id": users[2].id,
            "user_name": users[2].name,
            "user_college": users[2].college,
            "from_point": {"lat": 19.0760, "lng": 72.8777, "address": "IIT Bombay", "name": "Main Gate"},
            "to_point": {"lat": 19.1197, "lng": 72.9047, "address": "Powai", "name": "Powai Lake"},
            "story": "Late night ride back to campus. Felt safe and secure. This is what community means!",
            "tags": ["safe", "night", "grateful"],
            "distance_km": 4.5,
            "community_id": communities[2]["id"],
            "created_at": (now - timedelta(days=1))
        }
    ]
    
    for memory in memories:
        await db.memories.insert_one(memory)
    
    return {
        "message": "Campus seed data created successfully",
        "users": len(users),
        "routes": len(routes),
        "communities": len(communities),
        "planned_trips": len(planned_trips),
        "memories": len(memories)
    }
