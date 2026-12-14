from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from fastapi.middleware.cors import CORSMiddleware

from app.db.database import engine
from app.db.database import Base, engine


from app.db.models.user import User
from app.db.models.aadhar_document import Aadhaar
from app.db.models.driving_licence import DrivingLicence
from app.db.models.vehicle import Vehicle
from app.db.models.user_vehicle import UserVehicle
from app.db.models.vehicle_rc import VehicleRC
from app.db.models.ride import Ride
from app.db.models.host_stat import HostStat


from app.routes import auth, verification, rides ,vehicles ,community_rides


try:
    Base.metadata.create_all(bind=engine)
except Exception:
    pass

app = FastAPI(title="LiftOff Backend")


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    for err in exc.errors():
        msg = str(err.get("msg", ""))
        if "identical" in msg.lower():
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"detail": msg},
            )
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={"detail": exc.errors()},
    )

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?://.*",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(auth.user_router)
app.include_router(verification.router)
app.include_router(rides.router)
app.include_router(vehicles.router)
app.include_router(community_rides.router)


@app.get("/")
def home():
    return {
        "message": "LiftOff Backend Running"
    }


@app.get("/health/db")
def check_database():

    with engine.connect() as connection:

        result = connection.execute(
            text("SELECT version();")
        )

        version = result.scalar()

    return {
        "status": "Connected",
        "database": version
    }