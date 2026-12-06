import json
import math
import urllib.request
import urllib.error

from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from flight_predictor import predict_flight_risk
from agent import AeroTrustAgent


app = FastAPI(title="AeroTrust AI API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ==========================================
# ADS-B.LOL LIVE FLIGHT CONFIGURATION
# ==========================================

ADSB_BASE_URL = "https://api.adsb.lol/v2"


def calculate_distance_nm(lat1, lon1, lat2, lon2):
    """Calculate distance between two coordinates in nautical miles."""

    earth_radius_nm = 3440.065

    lat1 = math.radians(lat1)
    lat2 = math.radians(lat2)
    delta_lat = math.radians(lat2 - lat1)
    delta_lon = math.radians(lon2 - lon1)

    a = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1)
        * math.cos(lat2)
        * math.sin(delta_lon / 2) ** 2
    )

    return earth_radius_nm * 2 * math.atan2(
        math.sqrt(a),
        math.sqrt(1 - a)
    )


def get_live_aircraft(latitude, longitude, distance_nm):
    """Retrieve live aircraft from ADS-B.lol."""

    url = (
        f"{ADSB_BASE_URL}/lat/{latitude}/"
        f"lon/{longitude}/dist/{distance_nm}"
    )

    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "AeroTrust-AI/1.0"
        }
    )

    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.loads(response.read().decode())

    except urllib.error.HTTPError as error:
        print("ADS-B.lol HTTP error:", error.code)

        raise HTTPException(
            status_code=502,
            detail={
                "message": "ADS-B.lol flight data request failed.",
                "upstream_status": error.code
            }
        )

    except Exception as error:
        print("ADS-B.lol connection error:", repr(error))

        raise HTTPException(
            status_code=502,
            detail={
                "message": "Unable to connect to live flight data.",
                "error_type": type(error).__name__
            }
        )


# ==========================================
# REQUEST MODELS
# ==========================================

class FlightRiskRequest(BaseModel):
    delay_minutes: int
    weather: str
    congestion: str


class EquipmentInvestigationRequest(BaseModel):
    equipment_name: str


class ChatRequest(BaseModel):
    message: str
    delay_minutes: int | None = None
    weather: str | None = None
    congestion: str | None = None


# ==========================================
# HOME
# ==========================================

@app.get("/")
def home():
    return {
        "message": "AeroTrust AI API is running",
        "status": "online"
    }


# ==========================================
# LIVE FLIGHTS — ADS-B.LOL
# ==========================================

@app.get("/live-flights")
def live_flights(
    lamin: float = 24.5,
    lamax: float = 25.8,
    lomin: float = 54.5,
    lomax: float = 56.0
):

    if not (
        -90 <= lamin < lamax <= 90
        and -180 <= lomin < lomax <= 180
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid geographical bounding box."
        )

    # Find the center of the requested geographical area.
    center_lat = (lamin + lamax) / 2
    center_lon = (lomin + lomax) / 2

    # Calculate the radius needed to cover all four corners.
    corner_distances = [
        calculate_distance_nm(center_lat, center_lon, lamin, lomin),
        calculate_distance_nm(center_lat, center_lon, lamin, lomax),
        calculate_distance_nm(center_lat, center_lon, lamax, lomin),
        calculate_distance_nm(center_lat, center_lon, lamax, lomax)
    ]

    distance_nm = math.ceil(max(corner_distances))

    if distance_nm < 1:
        distance_nm = 1

    # ADS-B.lol nearby-aircraft endpoint supports up to 250 NM.
    if distance_nm > 250:
        raise HTTPException(
            status_code=400,
            detail=(
                "Requested area is too large for one live-flight query. "
                "Please select a smaller geographical area."
            )
        )

    data = get_live_aircraft(
        round(center_lat, 5),
        round(center_lon, 5),
        distance_nm
    )

    aircraft = []

    for plane in data.get("ac") or []:

        latitude = plane.get("lat")
        longitude = plane.get("lon")

        # Ignore aircraft without a valid position.
        if latitude is None or longitude is None:
            continue

        # Keep only aircraft inside the exact requested bounding box.
        if not (
            lamin <= latitude <= lamax
            and lomin <= longitude <= lomax
        ):
            continue

        altitude_baro = plane.get("alt_baro")
        altitude_geom = plane.get("alt_geom")

        altitude_ft = (
            altitude_geom
            if isinstance(altitude_geom, (int, float))
            else altitude_baro
            if isinstance(altitude_baro, (int, float))
            else None
        )

        speed_knots = plane.get("gs")

        heading = plane.get("track")

        on_ground = altitude_baro == "ground"

        aircraft.append({
            "icao24": plane.get("hex"),
            "callsign": (plane.get("flight") or "").strip(),
            "registration": plane.get("r"),
            "aircraft_type": plane.get("t"),

            "latitude": latitude,
            "longitude": longitude,

            "altitude_ft": (
                round(altitude_ft)
                if altitude_ft is not None
                else None
            ),

            "altitude_m": (
                round(altitude_ft * 0.3048, 1)
                if altitude_ft is not None
                else None
            ),

            "on_ground": on_ground,

            "speed_knots": speed_knots,

            "speed_kmh": (
                round(speed_knots * 1.852, 1)
                if isinstance(speed_knots, (int, float))
                else None
            ),

            "heading": heading,

            "vertical_rate_fpm": plane.get("baro_rate"),

            "last_position_seconds_ago": plane.get("seen_pos"),

            "last_message_seconds_ago": plane.get("seen")
        })

    return {
        "status": "live",
        "source": "ADS-B.lol",
        "aircraft_count": len(aircraft),
        "last_updated": datetime.now(timezone.utc).isoformat(),

        "search_area": {
            "lamin": lamin,
            "lamax": lamax,
            "lomin": lomin,
            "lomax": lomax,
            "center_latitude": center_lat,
            "center_longitude": center_lon,
            "radius_nm": distance_nm
        },

        "aircraft": aircraft
    }


# ==========================================
# EQUIPMENT INSPECTIONS
# ==========================================

@app.get("/inspections")
def get_inspections():

    agent = AeroTrustAgent()

    return agent.inspections.to_dict(orient="records")


# ==========================================
# EQUIPMENT OVERVIEW
# ==========================================

@app.get("/equipment-overview")
def equipment_overview():

    agent = AeroTrustAgent()

    return agent.get_equipment_overview()


# ==========================================
# INVESTIGATE EQUIPMENT
# ==========================================

@app.post("/investigate-equipment")
def investigate_equipment(request: EquipmentInvestigationRequest):

    agent = AeroTrustAgent()

    return agent.investigate_equipment(request.equipment_name)


# ==========================================
# EQUIPMENT REPORT
# ==========================================

@app.get("/equipment-report/{equipment_name}")
def equipment_report(equipment_name: str):

    agent = AeroTrustAgent()

    return {
        "report": agent.generate_report(equipment_name)
    }


# ==========================================
# FLIGHT RISK PREDICTION
# ==========================================

@app.post("/predict-risk")
def flight_risk(request: FlightRiskRequest):

    return predict_flight_risk(
        request.delay_minutes,
        request.weather,
        request.congestion
    )


# ==========================================
# AEROTRUST AI ASSISTANT
# ==========================================

@app.post("/chat")
def chat(request: ChatRequest):

    message = request.message.lower().strip()

    agent = AeroTrustAgent()

    equipment_aliases = {
        "gpu": "Ground Power Unit",
        "ground power unit": "Ground Power Unit",
        "baggage tug": "Baggage Tug",
        "aircraft tow tractor": "Aircraft Tow Tractor",
        "tow tractor": "Aircraft Tow Tractor",
        "acu": "Air Conditioning Unit",
        "air conditioning unit": "Air Conditioning Unit"
    }

    for alias, equipment_name in equipment_aliases.items():

        if alias in message:

            result = agent.investigate_equipment(equipment_name)

            return {
                "reply": (
                    f"I investigated {equipment_name}. "
                    f"Risk level: {result.get('risk_level', 'Unknown')}. "
                    f"Decision status: "
                    f"{result.get('decision_status', 'Not available')}."
                ),
                "equipment_analysis": result
            }

    if any(word in message for word in [
        "inspection",
        "equipment",
        "maintenance",
        "baggage",
        "ground operations"
    ]):

        overview = agent.get_equipment_overview()

        records = agent.inspections.to_dict(orient="records")

        return {
            "reply": (
                f"I checked {overview['total_equipment']} equipment records. "
                f"{overview['records_requiring_review']} records require review."
            ),
            "equipment_overview": overview,
            "inspections": records
        }

    if any(word in message for word in [
        "flight",
        "delay",
        "risk",
        "weather",
        "congestion"
    ]):

        if (
            request.delay_minutes is None
            or request.weather is None
            or request.congestion is None
        ):

            return {
                "reply": (
                    "Please provide delay_minutes, weather, "
                    "and congestion to calculate flight risk."
                )
            }

        result = predict_flight_risk(
            request.delay_minutes,
            request.weather,
            request.congestion
        )

        return {
            "reply": (
                f"Flight risk is {result['risk_level']} "
                f"with a score of {result['risk_score']}."
            ),
            "risk_analysis": result
        }

    return {
        "reply": (
            "I am AeroTrust AI. I can investigate ground equipment, "
            "review inspection records, generate reports, "
            "and analyze flight disruption risk."
        )
    }
