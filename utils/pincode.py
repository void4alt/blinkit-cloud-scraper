"""PIN code -> coordinates resolution with cache, Nominatim, India Post API, and regional tables.

Resolution order:
1. overrides file (data/pincode_overrides.json)
2. SQLite cache (data/hotwheels.db)
3. OpenStreetMap Nominatim
4. India Post Official Postal API (https://api.postalpincode.in) + District coordinates
5. State/Region prefix fallback for Maharashtra, Karnataka, and major metros.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import httpx

from config import BASE_DIR, Settings
from database import Database
from platforms.base import Location
from utils.helpers import RateLimiter, normalize_pincode

OVERRIDES_PATH = BASE_DIR / "data" / "pincode_overrides.json"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
POSTAL_PINCODE_URL = "https://api.postalpincode.in/pincode/"

DISTRICT_COORDS: dict[str, tuple[float, float, str, str]] = {
    # Maharashtra (All districts)
    "mumbai": (18.9388, 72.8354, "Mumbai", "Maharashtra"),
    "mumbai suburban": (19.0833, 72.8367, "Mumbai Suburban", "Maharashtra"),
    "pune": (18.5204, 73.8567, "Pune", "Maharashtra"),
    "thane": (19.2183, 72.9781, "Thane", "Maharashtra"),
    "raigad": (18.7516, 73.1589, "Raigad", "Maharashtra"),
    "navi mumbai": (19.0330, 73.0297, "Navi Mumbai", "Maharashtra"),
    "nashik": (19.9975, 73.7898, "Nashik", "Maharashtra"),
    "nagpur": (21.1458, 79.0882, "Nagpur", "Maharashtra"),
    "aurangabad": (19.8762, 75.3433, "Chhatrapati Sambhajinagar", "Maharashtra"),
    "chhatrapati sambhajinagar": (19.8762, 75.3433, "Chhatrapati Sambhajinagar", "Maharashtra"),
    "kolhapur": (16.7050, 74.2433, "Kolhapur", "Maharashtra"),
    "solapur": (17.6599, 75.9064, "Solapur", "Maharashtra"),
    "amravati": (20.9320, 77.7523, "Amravati", "Maharashtra"),
    "satara": (17.6805, 74.0183, "Satara", "Maharashtra"),
    "sangli": (16.8524, 74.5815, "Sangli", "Maharashtra"),
    "palghar": (19.6967, 72.7699, "Palghar", "Maharashtra"),
    "ahmednagar": (19.0948, 74.7480, "Ahmednagar", "Maharashtra"),
    "jalgaon": (21.0077, 75.5626, "Jalgaon", "Maharashtra"),
    "dhule": (20.9042, 74.7749, "Dhule", "Maharashtra"),
    "nanded": (19.1383, 77.3210, "Nanded", "Maharashtra"),
    "akola": (20.7002, 77.0082, "Akola", "Maharashtra"),
    "latur": (18.4088, 76.5604, "Latur", "Maharashtra"),
    "chandrapur": (19.9615, 79.2961, "Chandrapur", "Maharashtra"),
    "parbhani": (19.2644, 76.7719, "Parbhani", "Maharashtra"),
    "beed": (18.9891, 75.7601, "Beed", "Maharashtra"),
    "jalna": (19.8410, 75.8864, "Jalna", "Maharashtra"),
    "ratnagiri": (16.9902, 73.3120, "Ratnagiri", "Maharashtra"),
    "sindhudurg": (16.1264, 73.6993, "Sindhudurg", "Maharashtra"),
    "buldhana": (20.5310, 76.1837, "Buldhana", "Maharashtra"),
    "wardha": (20.7453, 78.6022, "Wardha", "Maharashtra"),
    "yavatmal": (20.3888, 78.1204, "Yavatmal", "Maharashtra"),
    "osmanabad": (18.1853, 76.0419, "Dharashiv", "Maharashtra"),
    "dharashiv": (18.1853, 76.0419, "Dharashiv", "Maharashtra"),
    "washim": (20.1066, 77.1340, "Washim", "Maharashtra"),
    "hingoli": (19.7173, 77.1472, "Hingoli", "Maharashtra"),
    "bhandara": (21.1714, 79.6548, "Bhandara", "Maharashtra"),
    "gondia": (21.4554, 80.1961, "Gondia", "Maharashtra"),
    "gadchiroli": (20.1809, 80.0034, "Gadchiroli", "Maharashtra"),
    "nandurbar": (21.3688, 74.2403, "Nandurbar", "Maharashtra"),
    # Karnataka (All districts)
    "bangalore": (12.9716, 77.5946, "Bengaluru", "Karnataka"),
    "bengaluru": (12.9716, 77.5946, "Bengaluru", "Karnataka"),
    "bangalore urban": (12.9716, 77.5946, "Bengaluru", "Karnataka"),
    "bengaluru urban": (12.9716, 77.5946, "Bengaluru", "Karnataka"),
    "bangalore rural": (13.2847, 77.5539, "Bengaluru Rural", "Karnataka"),
    "bengaluru rural": (13.2847, 77.5539, "Bengaluru Rural", "Karnataka"),
    "mysore": (12.2958, 76.6394, "Mysuru", "Karnataka"),
    "mysuru": (12.2958, 76.6394, "Mysuru", "Karnataka"),
    "dakshina kannada": (12.9141, 74.8560, "Mangaluru", "Karnataka"),
    "mangaluru": (12.9141, 74.8560, "Mangaluru", "Karnataka"),
    "mangalore": (12.9141, 74.8560, "Mangaluru", "Karnataka"),
    "dharwad": (15.3647, 75.1240, "Hubballi-Dharwad", "Karnataka"),
    "hubli": (15.3647, 75.1240, "Hubballi-Dharwad", "Karnataka"),
    "hubballi": (15.3647, 75.1240, "Hubballi-Dharwad", "Karnataka"),
    "belgaum": (15.8497, 74.4977, "Belagavi", "Karnataka"),
    "belagavi": (15.8497, 74.4977, "Belagavi", "Karnataka"),
    "udupi": (13.3409, 74.7421, "Udupi", "Karnataka"),
    "tumkur": (13.3409, 77.1010, "Tumakuru", "Karnataka"),
    "tumakuru": (13.3409, 77.1010, "Tumakuru", "Karnataka"),
    "hassan": (13.0072, 76.1032, "Hassan", "Karnataka"),
    "shimoga": (13.9299, 75.5681, "Shivamogga", "Karnataka"),
    "shivamogga": (13.9299, 75.5681, "Shivamogga", "Karnataka"),
    "davanagere": (14.4644, 75.9218, "Davanagere", "Karnataka"),
    "chikkamagaluru": (13.3153, 75.7754, "Chikkamagaluru", "Karnataka"),
    "chikmagalur": (13.3153, 75.7754, "Chikkamagaluru", "Karnataka"),
    "bellary": (15.1394, 76.9214, "Ballari", "Karnataka"),
    "ballari": (15.1394, 76.9214, "Ballari", "Karnataka"),
    "gulbarga": (17.3297, 76.8343, "Kalaburagi", "Karnataka"),
    "kalaburagi": (17.3297, 76.8343, "Kalaburagi", "Karnataka"),
    "bidar": (17.9104, 77.5199, "Bidar", "Karnataka"),
    "raichur": (16.2076, 77.3463, "Raichur", "Karnataka"),
    "bijapur": (16.8302, 75.7100, "Vijayapura", "Karnataka"),
    "vijayapura": (16.8302, 75.7100, "Vijayapura", "Karnataka"),
    "bagalkot": (16.1691, 75.6615, "Bagalkote", "Karnataka"),
    "bagalkote": (16.1691, 75.6615, "Bagalkote", "Karnataka"),
    "uttara kannada": (14.8185, 74.1303, "Karwar", "Karnataka"),
    "karwar": (14.8185, 74.1303, "Karwar", "Karnataka"),
    "kolar": (13.1358, 78.1340, "Kolar", "Karnataka"),
    "mandya": (12.5242, 76.8958, "Mandya", "Karnataka"),
    "kodagu": (12.4244, 75.7382, "Madikeri", "Karnataka"),
    "chamarajanagar": (11.9261, 76.9437, "Chamarajanagar", "Karnataka"),
    "koppal": (15.3444, 76.1557, "Koppal", "Karnataka"),
    "gadag": (15.4313, 75.6358, "Gadag", "Karnataka"),
    "haveri": (14.7952, 75.4022, "Haveri", "Karnataka"),
    "yadgir": (16.7644, 77.1378, "Yadgir", "Karnataka"),
    "chikkaballapur": (13.4325, 77.7275, "Chikkaballapur", "Karnataka"),
    "ramanagara": (12.7209, 77.2799, "Ramanagara", "Karnataka"),
    "vijayanagara": (15.2741, 76.3888, "Hospet", "Karnataka"),
    # Metros & Key Major Cities Across India
    "delhi": (28.6139, 77.2090, "New Delhi", "Delhi"),
    "new delhi": (28.6139, 77.2090, "New Delhi", "Delhi"),
    "central delhi": (28.6139, 77.2090, "New Delhi", "Delhi"),
    "south delhi": (28.5355, 77.1990, "South Delhi", "Delhi"),
    "south west delhi": (28.5921, 77.0460, "South West Delhi", "Delhi"),
    "north delhi": (28.6863, 77.2218, "North Delhi", "Delhi"),
    "east delhi": (28.6280, 77.2950, "East Delhi", "Delhi"),
    "west delhi": (28.6562, 77.1100, "West Delhi", "Delhi"),
    "gurgaon": (28.4595, 77.0266, "Gurugram", "Haryana"),
    "gurugram": (28.4595, 77.0266, "Gurugram", "Haryana"),
    "gautam buddha nagar": (28.5355, 77.3910, "Noida", "Uttar Pradesh"),
    "noida": (28.5355, 77.3910, "Noida", "Uttar Pradesh"),
    "ghaziabad": (28.6692, 77.4538, "Ghaziabad", "Uttar Pradesh"),
    "faridabad": (28.4089, 77.3178, "Faridabad", "Haryana"),
    "hyderabad": (17.3850, 78.4867, "Hyderabad", "Telangana"),
    "rangareddy": (17.3850, 78.4867, "Hyderabad", "Telangana"),
    "k.v.rangareddy": (17.3850, 78.4867, "Hyderabad", "Telangana"),
    "medchal": (17.6297, 78.4814, "Medchal", "Telangana"),
    "chennai": (13.0827, 80.2707, "Chennai", "Tamil Nadu"),
    "tiruvallur": (13.1438, 79.9079, "Tiruvallur", "Tamil Nadu"),
    "kancheepuram": (12.8342, 79.7036, "Kancheepuram", "Tamil Nadu"),
    "coimbatore": (11.0168, 76.9558, "Coimbatore", "Tamil Nadu"),
    "kolkata": (22.5726, 88.3639, "Kolkata", "West Bengal"),
    "howrah": (22.5958, 88.2636, "Howrah", "West Bengal"),
    "north 24 parganas": (22.7230, 88.4800, "North 24 Parganas", "West Bengal"),
    "south 24 parganas": (22.1352, 88.5440, "South 24 Parganas", "West Bengal"),
    "ahmedabad": (23.0225, 72.5714, "Ahmedabad", "Gujarat"),
    "surat": (21.1702, 72.8311, "Surat", "Gujarat"),
    "vadodara": (22.3072, 73.1812, "Vadodara", "Gujarat"),
    "jaipur": (26.9124, 75.7873, "Jaipur", "Rajasthan"),
    "lucknow": (26.8467, 80.9462, "Lucknow", "Uttar Pradesh"),
    "kanpur": (26.4499, 80.3319, "Kanpur", "Uttar Pradesh"),
    "chandigarh": (30.7333, 76.7794, "Chandigarh", "Chandigarh"),
    "ernakulam": (9.9816, 76.2999, "Kochi", "Kerala"),
    "kochi": (9.9312, 76.2673, "Kochi", "Kerala"),
    "thiruvananthapuram": (8.5241, 76.9366, "Thiruvananthapuram", "Kerala"),
    "visakhapatnam": (17.6868, 83.2185, "Visakhapatnam", "Andhra Pradesh"),
    "indore": (22.7196, 75.8577, "Indore", "Madhya Pradesh"),
    "bhopal": (23.2599, 77.4126, "Bhopal", "Madhya Pradesh"),
    "patna": (25.5941, 85.1376, "Patna", "Bihar"),
    "bhubaneswar": (20.2961, 85.8245, "Bhubaneswar", "Odisha"),
    "khordha": (20.1931, 85.6146, "Bhubaneswar", "Odisha"),
}

PREFIX_COORDS: dict[str, tuple[float, float, str, str]] = {
    "40": (19.0760, 72.8777, "Mumbai", "Maharashtra"),
    "41": (18.5204, 73.8567, "Pune", "Maharashtra"),
    "42": (19.9975, 73.7898, "Nashik", "Maharashtra"),
    "43": (19.8762, 75.3433, "Chhatrapati Sambhajinagar", "Maharashtra"),
    "44": (21.1458, 79.0882, "Nagpur", "Maharashtra"),
    "56": (12.9716, 77.5946, "Bengaluru", "Karnataka"),
    "57": (12.2958, 76.6394, "Mysuru", "Karnataka"),
    "58": (15.3647, 75.1240, "Hubballi-Dharwad", "Karnataka"),
    "59": (15.8497, 74.4977, "Belagavi", "Karnataka"),
    "11": (28.6139, 77.2090, "New Delhi", "Delhi"),
    "12": (28.4595, 77.0266, "Gurugram", "Haryana"),
    "13": (28.4595, 77.0266, "Haryana", "Haryana"),
    "20": (28.5355, 77.3910, "Noida", "Uttar Pradesh"),
    "50": (17.3850, 78.4867, "Hyderabad", "Telangana"),
    "60": (13.0827, 80.2707, "Chennai", "Tamil Nadu"),
    "70": (22.5726, 88.3639, "Kolkata", "West Bengal"),
    "38": (23.0225, 72.5714, "Ahmedabad", "Gujarat"),
    "39": (21.1702, 72.8311, "Surat", "Gujarat"),
    "30": (26.9124, 75.7873, "Jaipur", "Rajasthan"),
    "22": (26.8467, 80.9462, "Lucknow", "Uttar Pradesh"),
    "68": (9.9312, 76.2673, "Kochi", "Kerala"),
    "69": (8.5241, 76.9366, "Thiruvananthapuram", "Kerala"),
    "16": (30.7333, 76.7794, "Chandigarh", "Chandigarh"),
}


class PincodeResolver:
    def __init__(
        self,
        db: Database | None,
        settings: Settings,
        client: httpx.AsyncClient,
        logger: logging.Logger | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.client = client
        self.logger = logger or logging.getLogger("radar.pincode")
        self._overrides = self._load_overrides()
        self._memo: dict[str, Location] = {}
        self._limiter = RateLimiter(1.1)

    def _load_overrides(self) -> dict[str, dict[str, Any]]:
        if not OVERRIDES_PATH.exists():
            return {}
        try:
            payload = json.loads(OVERRIDES_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return payload if isinstance(payload, dict) else {}

    async def _geocode_nominatim(self, pin: str) -> Location | None:
        await self._limiter.acquire()
        try:
            response = await self.client.get(
                NOMINATIM_URL,
                params={
                    "postalcode": pin,
                    "country": "India",
                    "format": "jsonv2",
                    "addressdetails": 1,
                    "limit": 1,
                },
                headers={"User-Agent": self.settings.nominatim_user_agent},
                timeout=self.settings.request_timeout,
            )
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            self.logger.warning("geocode nominatim failed for %s: %s", pin, exc)
            return None

        if not isinstance(data, list) or not data:
            return None
        first = data[0]
        try:
            lat = float(first["lat"])
            lon = float(first["lon"])
        except (KeyError, TypeError, ValueError):
            return None
        address = first.get("address") or {}
        city = (
            address.get("city")
            or address.get("town")
            or address.get("suburb")
            or address.get("county")
        )
        state = address.get("state")
        return Location(
            pincode=pin, lat=lat, lon=lon, city=city, state=state, source="nominatim"
        )

    async def _geocode_indiapost(self, pin: str) -> Location | None:
        try:
            response = await self.client.get(
                f"{POSTAL_PINCODE_URL}{pin}",
                headers={"User-Agent": "HotWheelsRadarBot/2.0"},
                timeout=self.settings.request_timeout,
            )
            if response.status_code != 200:
                return None
            data = response.json()
            if not isinstance(data, list) or not data or data[0].get("Status") != "Success":
                return None
            offices = data[0].get("PostOffice") or []
            if not offices:
                return None
            first_po = offices[0]
            district = (first_po.get("District") or "").strip()
            state = (first_po.get("State") or "").strip()
            name = (first_po.get("Name") or "").strip()

            dist_key = district.lower()
            if dist_key in DISTRICT_COORDS:
                lat, lon, city_name, state_name = DISTRICT_COORDS[dist_key]
                return Location(
                    pincode=pin,
                    lat=lat,
                    lon=lon,
                    city=name or city_name,
                    state=state or state_name,
                    source="indiapost",
                )

            prefix_key = pin[:2]
            if prefix_key in PREFIX_COORDS:
                lat, lon, _, _ = PREFIX_COORDS[prefix_key]
                return Location(
                    pincode=pin,
                    lat=lat,
                    lon=lon,
                    city=name or district or "India",
                    state=state or "India",
                    source="indiapost_prefix",
                )
        except Exception as exc:
            self.logger.debug("indiapost lookup failed for %s: %s", pin, exc)
        return None

    def _fallback_prefix(self, pin: str) -> Location | None:
        prefix = pin[:2]
        if prefix in PREFIX_COORDS:
            lat, lon, city, state = PREFIX_COORDS[prefix]
            return Location(
                pincode=pin,
                lat=lat,
                lon=lon,
                city=city,
                state=state,
                source="prefix_fallback",
            )
        return None

    async def resolve(self, pincode: str) -> Location | None:
        pin = normalize_pincode(pincode)
        if pin is None:
            return None
        if pin in self._memo:
            return self._memo[pin]

        override = self._overrides.get(pin)
        if override and override.get("lat") is not None and override.get("lon") is not None:
            location = Location(
                pincode=pin,
                lat=float(override["lat"]),
                lon=float(override["lon"]),
                city=override.get("city"),
                state=override.get("state"),
                source="override",
            )
            self._memo[pin] = location
            return location

        cached = await self.db.pincode_get(pin) if self.db is not None else None
        if cached:
            location = Location(
                pincode=pin,
                lat=float(cached["lat"]),
                lon=float(cached["lon"]),
                city=cached["city"],
                state=cached["state"],
                source=cached["source"] or "cache",
            )
            self._memo[pin] = location
            return location

        if not self.settings.geocoding_enabled:
            return None

        # 1. Try Nominatim
        location = await self._geocode_nominatim(pin)

        # 2. Try India Post API + District lookup
        if location is None:
            location = await self._geocode_indiapost(pin)

        # 3. Try Prefix Fallback (Maharashtra 40-44, Karnataka 56-59, etc.)
        if location is None:
            location = self._fallback_prefix(pin)

        if location is not None:
            if self.db is not None:
                await self.db.pincode_set(
                    pin,
                    location.lat,
                    location.lon,
                    location.city,
                    location.state,
                    location.source,
                )
            self._memo[pin] = location
            return location

        self.logger.warning("could not resolve location for PIN %s across all providers", pin)
        return None

    async def describe(self, pincode: str) -> str:
        location = await self.resolve(pincode)
        if location is None:
            return "location unresolved"
        if location.city:
            return f"{location.city}, {location.state or 'India'}"
        return f"{location.lat:.4f}, {location.lon:.4f}"
