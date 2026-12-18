"""Поиск мест для прогноза через фиксированный HTTPS API Photon."""
import http.client
import json
import math
from urllib.parse import urlencode

from remote_settings import COUNTRY_CODE, WEATHER_NAME_INVALID, fail, valid_weather


LAYERS = ("district", "locality", "city", "county", "state")
MAX_RESPONSE = 256 * 1024
PLACE_TYPES = {"state": "Регион", "county": "Округ", "city": "Город", "town": "Город",
               "village": "Село", "hamlet": "Деревня", "suburb": "Район",
               "neighbourhood": "Микрорайон", "district": "Район", "locality": "Местность"}


def clean_text(value, size):
    if not isinstance(value, str):
        return ""
    return WEATHER_NAME_INVALID.sub("", value).strip().encode("utf-8")[:size].decode("utf-8", errors="ignore").rstrip()


def fetch_photon(query, country):
    parameters = [("q", query), ("limit", 8)]
    if country:
        parameters.append(("countrycode", country))
    parameters.extend(("layer", layer) for layer in LAYERS)
    connection = http.client.HTTPSConnection("photon.komoot.io", timeout=4.5)
    try:
        connection.request("GET", "/api/?" + urlencode(parameters),
                           headers={"Accept": "application/json", "User-Agent": "PetBox"})
        response = connection.getresponse()
        if response.status != 200:
            fail(503, "weather_unavailable")
        data = response.read(MAX_RESPONSE + 1)
        if len(data) > MAX_RESPONSE:
            fail(503, "weather_unavailable")
        document = json.loads(data)
        if not isinstance(document, dict) or not isinstance(document.get("features"), list):
            fail(503, "weather_unavailable")
        return document["features"]
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        fail(503, "weather_unavailable")
    finally:
        connection.close()


def search_places(query, country):
    if (not isinstance(query, str) or not 2 <= len(query.strip()) <= 64 or
            WEATHER_NAME_INVALID.search(query) is not None or not isinstance(country, str) or
            (country and COUNTRY_CODE.fullmatch(country) is None)):
        fail(400, "bad_weather_query")
    results = []
    for feature in fetch_photon(query.strip(), country)[:8]:
        if not isinstance(feature, dict):
            continue
        geometry, properties = feature.get("geometry"), feature.get("properties")
        if not isinstance(geometry, dict) or geometry.get("type") != "Point" or not isinstance(properties, dict):
            continue
        coordinates = geometry.get("coordinates")
        if not isinstance(coordinates, list) or len(coordinates) < 2:
            continue
        lon, lat = coordinates[:2]
        if (type(lon) not in (int, float) or type(lat) not in (int, float) or
                not -180 <= lon <= 180 or not -90 <= lat <= 90):
            continue
        code = properties.get("countrycode")
        code = code.upper() if isinstance(code, str) else ""
        if not COUNTRY_CODE.fullmatch(code):
            code = ""
        if country and code != country:
            continue
        place = {"lat": math.floor(lat * 100 + 0.5), "lon": math.floor(lon * 100 + 0.5),
                 "name": clean_text(properties.get("name"), 64), "country": code}
        if not valid_weather(place, False) or any(row["place"] == place for row in results):
            continue
        value, kind = properties.get("osm_value"), properties.get("type")
        type_caption = PLACE_TYPES.get(value, "") if isinstance(value, str) else ""
        if not type_caption and isinstance(kind, str):
            type_caption = PLACE_TYPES.get(kind, "")
        details = [type_caption] if type_caption else []
        for field in ("district", "city", "county", "state"):
            text = clean_text(properties.get(field), 128)
            if text and text != place["name"] and text not in details:
                details.append(text)
        results.append({"place": place, "details": details})
    return results
