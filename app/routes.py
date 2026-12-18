import base64
import hmac
import json
import math
import time
from datetime import datetime, timezone

from flask import (
    Blueprint,
    Response,
    current_app,
    jsonify,
    render_template,
    request,
    send_from_directory,
)

from .db import get_db

bp = Blueprint("main", __name__)


def _parse_ts(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _check_basic_auth(expected_user: str, expected_pw: str | None) -> bool:
    if not expected_pw:
        return False

    header = request.headers.get("Authorization", "")
    if not header.startswith("Basic "):
        return False

    try:
        decoded = base64.b64decode(header[6:]).decode("utf-8")
        user, _, password = decoded.partition(":")
    except (ValueError, UnicodeDecodeError):
        return False

    return hmac.compare_digest(user, expected_user) and hmac.compare_digest(
        password, expected_pw
    )


def _unauthorized(realm: str) -> Response:
    resp = jsonify(error="unauthorized")
    resp.status_code = 401
    resp.headers["WWW-Authenticate"] = f'Basic realm="{realm}"'
    return resp


def _require_viewer() -> Response | None:
    cfg = current_app.config
    if _check_basic_auth(cfg["VIEWER_USERNAME"], cfg.get("VIEWER_PASSWORD")):
        return None
    return _unauthorized("timeline")


def _require_api_token() -> Response | None:
    expected = current_app.config.get("API_TOKEN")
    if not expected:
        resp = jsonify(error="unauthorized")
        resp.status_code = 401
        return resp

    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        resp = jsonify(error="unauthorized")
        resp.status_code = 401
        resp.headers["WWW-Authenticate"] = 'Bearer realm="timeline-api"'
        return resp

    if not hmac.compare_digest(header[7:], expected):
        resp = jsonify(error="unauthorized")
        resp.status_code = 401
        resp.headers["WWW-Authenticate"] = 'Bearer realm="timeline-api"'
        return resp

    return None


def _store_location(payload: dict) -> None:
    db = get_db()
    db.execute(
        """
        INSERT INTO locations
            (tst, tid, lat, lon, acc, alt, vel, cog, batt, bs, conn, trigger,
             raw, received_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            payload.get("tst"),
            payload.get("tid"),
            payload.get("lat"),
            payload.get("lon"),
            payload.get("acc"),
            payload.get("alt"),
            payload.get("vel"),
            payload.get("cog"),
            payload.get("batt"),
            payload.get("bs"),
            payload.get("conn"),
            payload.get("t"),
            json.dumps(payload, separators=(",", ":")),
            int(time.time()),
        ),
    )
    db.commit()


@bp.post("/pub")
def pub() -> Response:
    cfg = current_app.config
    if not _check_basic_auth(cfg["OWNTRACKS_USERNAME"], cfg.get("OWNTRACKS_PASSWORD")):
        return _unauthorized("owntracks")

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="invalid payload"), 400

    if payload.get("_type") == "location":
        if payload.get("lat") is None or payload.get("lon") is None:
            return jsonify(error="missing lat/lon"), 400
        _store_location(payload)

    return jsonify([])


@bp.get("/api/points")
def points() -> Response:
    if (deny := _require_viewer()) is not None:
        return deny

    frm = _parse_ts(request.args.get("from"))
    to = _parse_ts(request.args.get("to"))

    sql = (
        "SELECT id, tst, tid, lat, lon, acc, alt, vel, cog, batt, spurious "
        "FROM locations"
    )
    clauses: list[str] = []
    params: list[int] = []
    if frm is not None:
        clauses.append("tst >= ?")
        params.append(frm)
    if to is not None:
        clauses.append("tst <= ?")
        params.append(to)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY tst ASC"

    rows = get_db().execute(sql, params).fetchall()

    features = [
        {
            "type": "Feature",
            "geometry": {
                "type": "Point",
                "coordinates": [row["lon"], row["lat"]],
            },
            "properties": {
                "id": row["id"],
                "tst": row["tst"],
                "tid": row["tid"],
                "acc": row["acc"],
                "alt": row["alt"],
                "vel": row["vel"],
                "cog": row["cog"],
                "batt": row["batt"],
                "spurious": bool(row["spurious"]),
            },
        }
        for row in rows
    ]

    return jsonify({"type": "FeatureCollection", "features": features})


@bp.post("/api/points/<int:point_id>/spurious")
def set_spurious(point_id: int) -> Response:
    if (deny := _require_viewer()) is not None:
        return deny

    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("spurious"), bool):
        return jsonify(error="missing spurious bool"), 400

    db = get_db()
    cur = db.execute(
        "UPDATE locations SET spurious = ? WHERE id = ?",
        (1 if body["spurious"] else 0, point_id),
    )
    db.commit()
    if cur.rowcount == 0:
        return jsonify(error="not found"), 404
    return jsonify(id=point_id, spurious=body["spurious"])


@bp.post("/api/points/spurious_radius")
def set_spurious_radius() -> Response:
    if (deny := _require_viewer()) is not None:
        return deny

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error="invalid body"), 400
    try:
        lat = float(body["lat"])
        lon = float(body["lon"])
        radius_m = float(body.get("radius_m", 5))
        spurious = bool(body["spurious"])
    except (KeyError, TypeError, ValueError):
        return jsonify(error="missing lat/lon/spurious"), 400
    tid = body.get("tid")
    if tid is not None and not isinstance(tid, str):
        return jsonify(error="invalid tid"), 400

    # Bounding-box prefilter, then haversine for precise distance.
    lat_delta = radius_m / 111000.0
    lon_delta = radius_m / (111000.0 * max(math.cos(math.radians(lat)), 1e-6))

    db = get_db()
    sql = (
        "SELECT id, lat, lon FROM locations "
        "WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?"
    )
    params: list = [lat - lat_delta, lat + lat_delta, lon - lon_delta, lon + lon_delta]
    if tid is not None:
        sql += " AND tid = ?"
        params.append(tid)
    rows = db.execute(sql, params).fetchall()

    phi1 = math.radians(lat)
    cos_phi1 = math.cos(phi1)
    ids: list[int] = []
    for row in rows:
        phi2 = math.radians(row["lat"])
        dphi = phi2 - phi1
        dlam = math.radians(row["lon"] - lon)
        a = math.sin(dphi / 2) ** 2 + cos_phi1 * math.cos(phi2) * math.sin(dlam / 2) ** 2
        if 2 * 6371000.0 * math.asin(math.sqrt(a)) <= radius_m:
            ids.append(row["id"])

    if not ids:
        return jsonify(count=0)

    placeholders = ",".join("?" * len(ids))
    db.execute(
        f"UPDATE locations SET spurious = ? WHERE id IN ({placeholders})",
        [1 if spurious else 0, *ids],
    )
    db.commit()
    return jsonify(count=len(ids))


@bp.get("/api/latest")
def latest() -> Response:
    if (deny := _require_viewer()) is not None:
        return deny

    # Walk the distinct tids via idx_locations_tid_tst (a skip-scan), then
    # seek each tid's newest non-spurious row. A window function over the
    # whole table here was a full scan that grew until uWSGI killed workers.
    rows = get_db().execute(
        """
        WITH RECURSIVE tids(tid) AS (
            SELECT MIN(tid) FROM locations
            UNION ALL
            SELECT (SELECT MIN(tid) FROM locations WHERE tid > tids.tid)
            FROM tids WHERE tid IS NOT NULL
        )
        SELECT l.tst, l.tid, l.lat, l.lon, l.acc, l.alt, l.vel, l.cog, l.batt
        FROM tids
        JOIN locations l ON l.id = (
            SELECT id FROM locations
            WHERE tid = tids.tid AND spurious = 0
            ORDER BY tst DESC, id DESC
            LIMIT 1
        )
        """
    ).fetchall()

    features = [
        {
            "type": "Feature",
            "geometry": {
                "type": "Point",
                "coordinates": [row["lon"], row["lat"]],
            },
            "properties": {
                "tst": row["tst"],
                "tid": row["tid"],
                "acc": row["acc"],
                "alt": row["alt"],
                "vel": row["vel"],
                "cog": row["cog"],
                "batt": row["batt"],
            },
        }
        for row in rows
    ]

    return jsonify({"type": "FeatureCollection", "features": features})


@bp.get("/api/v1/locations")
def api_locations() -> Response:
    if (deny := _require_api_token()) is not None:
        return deny

    tid = request.args.get("tid")
    if not tid:
        return jsonify(error="missing tid"), 400

    frm = _parse_ts(request.args.get("from"))
    to = _parse_ts(request.args.get("to"))

    cfg = current_app.config
    max_limit = cfg["API_MAX_LIMIT"]
    default_limit = cfg["API_DEFAULT_LIMIT"]
    limit_arg = request.args.get("limit")
    if limit_arg is None:
        limit = default_limit
    else:
        try:
            limit = int(limit_arg)
        except ValueError:
            return jsonify(error="invalid limit"), 400
        if limit < 1:
            return jsonify(error="invalid limit"), 400
        limit = min(limit, max_limit)

    include_spurious = request.args.get("include_spurious", "").lower() in (
        "1",
        "true",
        "yes",
    )

    sql = "SELECT tst, lat, lon FROM locations WHERE tid = ?"
    params: list = [tid]
    if not include_spurious:
        sql += " AND spurious = 0"
    if frm is not None:
        sql += " AND tst >= ?"
        params.append(frm)
    if to is not None:
        sql += " AND tst <= ?"
        params.append(to)
    sql += " ORDER BY tst ASC LIMIT ?"
    params.append(limit)

    rows = get_db().execute(sql, params).fetchall()

    return jsonify(
        [
            {"tst": row["tst"], "lat": row["lat"], "lon": row["lon"]}
            for row in rows
        ]
    )


@bp.get("/")
def map_page() -> Response:
    if (deny := _require_viewer()) is not None:
        return deny
    return render_template("map.html")


@bp.get("/manifest.json")
def web_manifest() -> Response:
    """PWA manifest. Unauthenticated on purpose: Chrome fetches the manifest
    without credentials, so a 401 here would quietly make the app
    uninstallable. It holds only the name, colours and icon paths."""
    resp = send_from_directory(
        current_app.static_folder, "manifest.json",
        mimetype="application/manifest+json",
    )
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@bp.get("/sw.js")
def service_worker() -> Response:
    """Service worker, served from the site root. A worker can only control
    pages inside the directory its script lives in, so /static/sw.js would
    only cover /static/. Unauthenticated, as the browser fetches it without
    credentials. no-cache so the browser checks for a new version on every
    load."""
    resp = send_from_directory(
        current_app.static_folder, "sw.js", mimetype="application/javascript"
    )
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@bp.get("/healthz")
def healthz() -> Response:
    return jsonify(ok=True)
