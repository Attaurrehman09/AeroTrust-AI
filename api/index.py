import os
import json
import time
import urllib.parse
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
# OPENSKY CONFIGURATION
# ==========================================

OPENSKY_TOKEN_URL = (
    "https://auth.opensky-network.org/auth/realms/opensky-network/"
    "protocol/openid-connect/token"
)

OPENSKY_STATES_URL = "https://opensky-network.org/api/states/all"

_cached_token = None
_token_expires_at = 0


def get_opensky_token():

    global _cached_token, _token_expires_at

    if _cached_token and time.time() < _token_expires_at - 60:
        return _cached_token

    client_id = os.getenv("OPENSKY_CLIENT_ID")
    client_secret = os.getenv("OPENSKY_CLIENT_SECRET")

    if not client_id or not client_secret:
        raise HTTPException(
            status_code=503,
            detail="OpenSky credentials are missing in Vercel."
        )

    form_data = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret
    }).encode()

    request = urllib.request.Request(
        OPENSKY_TOKEN_URL,
        data=form_data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json"
        },
        method="POST"
    )

    try:

        with urllib.request.urlopen(request, timeout=20) as response:
            token_data = json.loads(response.read().decode())

        access_token = token_data.get("access_token")

        if not access_token:
            raise ValueError("OpenSky response did not contain an access token.")

        _cached_token = access_token

        _token_expires_at = time.time() + int(
            token_data.get("expires_in", 1800)
        )

        return _cached_token

    except urllib.error.HTTPError as error:

        status_code = error.code

        try:
            body = error.read().decode(errors="replace")
            error_data = json.loads(body)
            safe_error = (
                error_data.get("error_description")
                or error_data.get("error")
                or "Authentication rejected"
            )
        except Exception:
            safe_error = "Authentication request rejected"

        print("OpenSky authentication HTTP status:", status_code)
        print("OpenSky authentication message:", safe_error)

        raise HTTPException(
            status_code=502,
            detail={
                "message": "OpenSky authentication failed.",
                "upstream_status": status_code,
                "reason": str(safe_error)[:250]
            }
        )

    except Exception as error:

        print("OpenSky authentication exception:", repr(error))

        raise HTTPException(
            status_code=502,
            detail={
                "message": "OpenSky authentication request failed.",
                "error_type": type(error).__name__,
                "reason": str(error)[:250]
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
# OPENSKY LIVE FLIGHTS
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

    area = (lamax - lamin) * (lomax - lomin)

    if area > 25:
        raise HTTPException(
            status_code=400,
            detail="Search area exceeds the 25 square degree limit."
        )

    token = get_opensky_token()

    params = urllib.parse.urlencode({
        "lamin": lamin,
        "lamax": lamax,
        "lomin": lomin,
        "lomax": lomax
    })

    request = urllib.request.Request(
        f"{OPENSKY_STATES_URL}?{params}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json"
        }
    )

    try:

        with urllib.request.urlopen(request, timeout=25) as response:
            data = json.loads(response.read().decode())

    except urllib.error.HTTPError as error:

        if error.code == 401:
            _clear_token()

        raise HTTPException(
            status_code=502,
            detail={
                "message": "OpenSky aircraft data request failed.",
                "upstream_status": error.code
            }
        )

    except Exception as error:

        print("OpenSky aircraft request error:", repr(error))

        raise HTTPException(
            status_code=502,
            detail="Unable to retrieve aircraft data."
        )

    aircraft = []

    for state in data.get("states") or []:

        longitude = state[5]
        latitude = state[6]

        if longitude is None or latitude is None:
            continue

        altitude = state[13] if state[13] is not None else state[7]
        velocity = state[9]

        aircraft.append({
            "icao24": state[0],
            "callsign": (state[1] or "").strip(),
            "origin_country": state[2],
            "longitude": longitude,
            "latitude": latitude,
            "altitude_m": altitude,
            "altitude_ft": (
                round(altitude * 3.28084)
                if altitude is not None else None
            ),
            "on_ground": state[8],
            "velocity_ms": velocity,
            "speed_kmh": (
                round(velocity * 3.6, 1)
                if velocity is not None else None
            ),
            "heading": state[10],
            "vertical_rate_ms": state[11],
            "last_contact": (
                datetime.fromtimestamp(
                    state[4], timezone.utc
                ).isoformat()
                if state[4] else None
            )
        })

    return {
        "status": "live",
        "source": "OpenSky Network",
        "aircraft_count": len(aircraft),
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "search_area": {
            "lamin": lamin,
            "lamax": lamax,
            "lomin": lomin,
            "lomax": lomax
        },
        "aircraft": aircraft
    }


def _clear_token():

    global _cached_token, _token_expires_at

    _cached_token = None
    _token_expires_at = 0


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
