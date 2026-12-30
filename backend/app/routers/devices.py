from datetime import datetime, timedelta
import logging
import re
from typing import Annotated, List, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Query, status, File, UploadFile
from pydantic import BaseModel

from app.dependencies import get_current_account, get_mongo_service
from app.models.admin import AdminInDB, SuperUserInDB
from app.models.user import UserInDB
from app.services.mongodb import MongoService
from app.services.device_binding import bind_device_service, unbind_device_service
from app.services.device_name_import import (
    ImportWorkbookError,
    MAX_WORKBOOK_BYTES,
    parse_device_name_workbook,
)
from bson import ObjectId


router = APIRouter(prefix="/api", tags=["devices"])
logger = logging.getLogger(__name__)

# Device is considered online if it has a location update within this many minutes .... 
ONLINE_THRESHOLD_MINUTES = 720  # 12 hours


def _fmt_dt(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):
        return value
    return str(value)


def _get_device_status(latest_timestamp) -> str:
    """Determine if device is online or offline based on latest location timestamp."""
    if not latest_timestamp:
        return "offline"
    if isinstance(latest_timestamp, dict):
        latest_timestamp = latest_timestamp.get("timestamp") or latest_timestamp.get("timestamps")
    if not latest_timestamp:
        return "offline"
    if isinstance(latest_timestamp, str):
        try:
            latest_timestamp = datetime.fromisoformat(latest_timestamp.replace("Z", "+00:00"))
        except Exception:
            return "offline"
    if not isinstance(latest_timestamp, datetime):
        return "offline"
    # Strip timezone for naive UTC comparison — stored timestamps are naive UTC
    if latest_timestamp.tzinfo is not None:
        latest_timestamp = latest_timestamp.replace(tzinfo=None)
    if (datetime.utcnow() - latest_timestamp) < timedelta(minutes=ONLINE_THRESHOLD_MINUTES):
        return "online"
    return "offline"


async def _enrich_device(doc: dict, user: UserInDB, mongo: MongoService) -> dict:
    """Build a full device row matching the shape DevicesTable expects."""
    device_sn = doc.get("sn")

    latest_loc = await mongo.db["latestLocation"].find_one(
        {"sn": device_sn},
        sort=[("timestamps", -1)],
    )
    latest_timestamp = latest_loc.get("timestamps") if latest_loc else None
    data_retrieval_time = _fmt_dt(latest_timestamp)

    device_status = _get_device_status(latest_timestamp) if latest_timestamp else "offline"

    # assigned_user_name — use the label entered at bind time (stored as device name),
    # fall back to the user's account name or email
    assigned_user_name = doc.get("name") or user.name or user.email or None

    # assigned_name — label used by the UI when `name` is empty.
    assigned_name = doc.get("assigned_name") or doc.get("name") or device_sn

    # client — stored on the device doc at bind time
    client = doc.get("client") or None

    landmark = (latest_loc.get("landmark") if latest_loc else None) or doc.get("landmark") or doc.get("lastLocation")
    lat = latest_loc.get("lat") if latest_loc else doc.get("lat")
    lng = (latest_loc.get("long") if latest_loc.get("long") is not None else latest_loc.get("lng")) if latest_loc else doc.get("lng")

    pricing = await mongo.get_pricing()
    price_val = pricing.get("price", 0.0)
    curr_val = pricing.get("currency", "PKR")

    return {
        "sn":                 device_sn,
        "name":               doc.get("name", ""),
        "assigned_name":     assigned_name,
        "client":             client,
        "category":           doc.get("category") or None,
        "status":             device_status,
        "assigned_user_name": assigned_user_name,
        "assigned_user_id":   str(user.id),
        # Frontend legacy alias (used by dashboard pages).
        "assignedUser":      assigned_user_name,
        "dataRetrievalTime":  data_retrieval_time,
        "landmark":           landmark,
        "lastLocation":       landmark,
        "lat":                lat,
        "lng":                lng,
        "bindTime":           _fmt_dt(doc.get("bound_at")),
        "local_id":           str(doc.get("_id")),
        "mac":                doc.get("mac") or None,
        "price":              price_val,
        "currency":           curr_val,
    }


def _to_oid(value) -> ObjectId | None:
    if value is None:
        return None
    if isinstance(value, ObjectId):
        return value
    try:
        return ObjectId(str(value))
    except Exception:
        return None


def _is_fleet_account(account) -> bool:
    """True for accounts that manage a fleet (admin or super user), not a plain user."""
    return isinstance(account, (AdminInDB, SuperUserInDB))


def _fleet_base_query(account) -> dict:
    """Base mongo filter over `devices` for an admin / super user fleet view."""
    if isinstance(account, SuperUserInDB):
        return {"superuser_id": _to_oid(account.id)}
    return {"admin_id": _to_oid(account.id)}


def _owns_device_doc(account, doc: dict) -> bool:
    """Whether a fleet account owns a raw device doc."""
    if isinstance(account, SuperUserInDB):
        return str(doc.get("superuser_id") or "") == str(account.id)
    return str(doc.get("admin_id") or "") == str(account.id)


async def _load_latest_location_map(mongo: MongoService, sns: list[str]) -> dict[str, dict]:
    if not sns:
        return {}

    latest_by_sn: dict[str, dict] = {}
    pipeline = [
        {"$match": {"sn": {"$in": sns}}},
        {"$sort": {"timestamps": -1}},
        {"$group": {
            "_id": "$sn",
            "timestamp": {"$first": "$timestamps"},
            "landmark": {"$first": "$landmark"},
            "lat": {"$first": "$lat"},
            "lng": {"$first": "$long"},
        }},
    ]
    async for row in mongo.db["latestLocation"].aggregate(pipeline):
        latest_by_sn[str(row["_id"])] = {
            "timestamp": row.get("timestamp"),
            "landmark": row.get("landmark"),
            "lat": row.get("lat"),
            "lng": row.get("lng"),
        }
    return latest_by_sn


def _device_row(
    doc: dict,
    latest_loc: dict | datetime | None,
    *,
    assigned_user_id: str | None = None,
    assigned_user_name: str | None = None,
    price: float = 0.0,
    currency: str = "PKR",
) -> dict:
    loc_dict = latest_loc if isinstance(latest_loc, dict) else ({"timestamp": latest_loc} if isinstance(latest_loc, (datetime, str)) else {})
    latest_timestamp = loc_dict.get("timestamp")
    landmark = loc_dict.get("landmark") or doc.get("landmark") or doc.get("lastLocation") or None
    lat = loc_dict.get("lat") if loc_dict.get("lat") is not None else doc.get("lat")
    lng = loc_dict.get("lng") if loc_dict.get("lng") is not None else doc.get("lng")
    device_sn = doc.get("sn")
    device_name = doc.get("name", "") or ""
    assigned_name = (
        doc.get("assigned_name")
        or (device_name if device_name and device_name != device_sn else None)
        or device_sn
    )
    return {
        "sn": device_sn,
        "local_id": str(doc.get("_id")),
        "name": device_name,
        "assigned_name": assigned_name,
        "client": doc.get("client") or None,
        "category": doc.get("category") or None,
        "status": _get_device_status(latest_timestamp) if latest_timestamp else "offline",
        "assigned_user_name": assigned_user_name,
        "assigned_user_id": assigned_user_id,
        "assignedUser": assigned_user_name,
        "superuser_id": str(doc.get("superuser_id")) if doc.get("superuser_id") else None,
        "dataRetrievalTime": _fmt_dt(latest_timestamp) if latest_timestamp else None,
        "landmark": landmark,
        "lastLocation": landmark,
        "lat": lat,
        "lng": lng,
        "bindTime": _fmt_dt(doc.get("bound_at")),
        "region": doc.get("region") or None,
        "zone": doc.get("zone") or None,
        "fence_zone_ids": doc.get("fence_zone_ids") or [],
        "local_only": bool(doc.get("local_only")) if doc.get("local_only") is not None else None,
        "datapoint_count": doc.get("datapoint_count", 0),
        "last_seen": doc.get("last_seen") or doc.get("lastSeen") or None,
        "first_seen": doc.get("first_seen") or None,
        "mac": doc.get("mac") or None,
        "price": price,
        "currency": currency,
    }


def _paged_response(items: list[dict], page: int, limit: int, total: int) -> dict:
    total_pages = max(1, (total + limit - 1) // limit) if limit > 0 else 1
    return {
        "devices": items,
        "page": page,
        "limit": limit,
        "total": total,
        "total_pages": total_pages,
        "has_next": page < total_pages,
        "has_prev": page > 1,
    }


async def _load_users_map(mongo: MongoService, user_ids: list[ObjectId]) -> dict[str, dict]:
    users_by_id: dict[str, dict] = {}
    if not user_ids:
        return users_by_id

    async for user_doc in mongo.accounts.find({"_id": {"$in": user_ids}, "role": "user"}):
        users_by_id[str(user_doc["_id"])] = user_doc
    return users_by_id


def _text_regex(term: str) -> dict:
    return {"$regex": re.escape(term.strip()), "$options": "i"}


def _doc_matches_search(doc: dict, term: str, *, extra: str = "") -> bool:
    if not term:
        return True
    haystack = " ".join(
        filter(
            None,
            [
                str(doc.get("sn") or ""),
                str(doc.get("name") or ""),
                str(doc.get("client") or ""),
                str(doc.get("assigned_name") or ""),
                extra,
            ],
        )
    ).lower()
    return term.lower() in haystack


def _doc_matches_sn_name_search(doc: dict, term: str) -> bool:
    """Match device serial number or locator/sticker display name only."""
    if not term:
        return True
    haystack = " ".join(
        filter(
            None,
            [
                str(doc.get("sn") or ""),
                str(doc.get("name") or ""),
                str(doc.get("assigned_name") or ""),
            ],
        )
    ).lower()
    return term.lower() in haystack


async def _build_admin_device_query(
    mongo: MongoService,
    base: dict,
    search: str | None,
    *,
    sn_name_only: bool = False,
) -> dict:
    query: dict = dict(base)
    term = (search or "").strip()
    if not term:
        return query

    regex = _text_regex(term)
    or_clauses: list[dict] = [
        {"sn": regex},
        {"name": regex},
    ]
    if not sn_name_only:
        or_clauses.extend([
            {"client": regex},
            {"assigned_name": regex},
        ])
        user_ids: list[ObjectId] = []
        async for user_doc in mongo.accounts.find(
            {"$or": [{"name": regex}, {"email": regex}], "role": "user"}
        ):
            uid = _to_oid(user_doc.get("_id"))
            if uid:
                user_ids.append(uid)
        if user_ids:
            or_clauses.append({"user_id": {"$in": user_ids}})

    return {"$and": [query, {"$or": or_clauses}]}


async def _apply_status_filter_to_query(mongo: MongoService, query: dict, status_filter: str) -> dict:
    if status_filter == "assigned":
        return {"$and": [query, {"user_id": {"$ne": None}}]}
    if status_filter == "unassigned":
        return {"$and": [query, {"user_id": None}]}
    if status_filter not in ("online", "offline"):
        return query

    sns: list[str] = []
    async for doc in mongo.devices.find(query, {"sn": 1}):
        sn = doc.get("sn")
        if sn:
            sns.append(str(sn))

    if not sns:
        return {"$and": [query, {"sn": {"$in": []}}]}

    latest_by_sn = await _load_latest_location_map(mongo, sns)
    if status_filter == "online":
        matched = [sn for sn in sns if _get_device_status(latest_by_sn.get(sn)) == "online"]
    else:
        matched = [sn for sn in sns if _get_device_status(latest_by_sn.get(sn)) != "online"]

    return {"$and": [query, {"sn": {"$in": matched}}]}


def _apply_device_type_filter(query: dict, device_type: str | None) -> dict:
    """Inject a sticker/locator SN-pattern filter into an existing query dict."""
    if device_type == "sticker":
        return {"$and": [query, {"sn": {"$regex": r"^\d+$"}}]}
    if device_type == "locator":
        return {"$and": [query, {"sn": {"$not": {"$regex": r"^\d+$"}}}]}
    return query


def _sn_matches_type(sn: str | None, device_type: str | None) -> bool:
    if device_type is None or device_type == "all":
        return True
    if not sn:
        return False
    is_sticker = bool(re.match(r"^\d+$", str(sn)))
    if device_type == "sticker":
        return is_sticker
    if device_type == "locator":
        return not is_sticker
    return True


async def _list_devices_page(
    account: Union[AdminInDB, UserInDB],
    mongo: MongoService,
    page: int,
    limit: int,
    search: str | None = None,
    status_filter: str = "all",
    device_type: str | None = None,
    search_scope: str | None = None,
) -> dict:
    offset = (page - 1) * limit
    term = (search or "").strip()
    sn_name_only = search_scope == "sn_name"
    user_label = ""
    pricing = await mongo.get_pricing()
    price_val = pricing.get("price", 0.0)
    curr_val = pricing.get("currency", "PKR")

    if isinstance(account, UserInDB) and not sn_name_only:
        user_label = " ".join(filter(None, [account.name or "", account.email or ""]))

    if isinstance(account, UserInDB):
        ids = list(account.devices or [])
        if not ids:
            return _paged_response([], page, limit, 0)

        docs = await mongo.devices.find({"_id": {"$in": ids}}).to_list(len(ids))
        docs_by_id = {str(doc["_id"]): doc for doc in docs}
        ordered_docs = [docs_by_id[str(oid)] for oid in ids if str(oid) in docs_by_id]

        if term:
            if sn_name_only:
                ordered_docs = [
                    doc for doc in ordered_docs
                    if _doc_matches_sn_name_search(doc, term)
                ]
            else:
                ordered_docs = [
                    doc for doc in ordered_docs
                    if _doc_matches_search(doc, term, extra=user_label)
                ]

        if device_type in ("sticker", "locator"):
            ordered_docs = [
                doc for doc in ordered_docs
                if _sn_matches_type(str(doc.get("sn") or ""), device_type)
            ]

        if status_filter == "unassigned":
            ordered_docs = []
        elif status_filter in ("online", "offline"):
            sns = [str(doc.get("sn")) for doc in ordered_docs if doc.get("sn")]
            latest_by_sn = await _load_latest_location_map(mongo, sns)
            if status_filter == "online":
                ordered_docs = [
                    doc for doc in ordered_docs
                    if _get_device_status(latest_by_sn.get(str(doc.get("sn")))) == "online"
                ]
            else:
                ordered_docs = [
                    doc for doc in ordered_docs
                    if _get_device_status(latest_by_sn.get(str(doc.get("sn")))) != "online"
                ]

        total = len(ordered_docs)
        page_docs = ordered_docs[offset:offset + limit]
        if not page_docs:
            return _paged_response([], page, limit, total)

        latest_by_sn = await _load_latest_location_map(
            mongo,
            [str(doc.get("sn")) for doc in page_docs if doc.get("sn")],
        )
        user_name = (account.name or account.email) if hasattr(account, "name") else account.email
        items = [
            _device_row(
                doc,
                latest_by_sn.get(str(doc.get("sn"))),
                assigned_user_id=str(account.id),
                assigned_user_name=user_name,
                price=price_val,
                currency=curr_val,
            )
            for doc in page_docs
        ]
        return _paged_response(items, page, limit, total)

    query = await _build_admin_device_query(mongo, _fleet_base_query(account), term, sn_name_only=sn_name_only)
    query = _apply_device_type_filter(query, device_type)
    query = await _apply_status_filter_to_query(mongo, query, status_filter)

    # Fetch all matching SNs so we can sort online devices first across pages
    all_sn_docs = await mongo.devices.find(query, {"sn": 1}).sort("sn", 1).to_list(None)
    all_sns = [str(d.get("sn")) for d in all_sn_docs if d.get("sn")]
    total = len(all_sns)
    if not all_sns:
        return _paged_response([], page, limit, total)

    # Load all timestamps once; sort online devices first, then alphabetically
    latest_by_sn = await _load_latest_location_map(mongo, all_sns)
    all_sns.sort(key=lambda sn: (0 if _get_device_status(latest_by_sn.get(sn)) == "online" else 1, sn))

    page_sns = all_sns[offset:offset + limit]
    if not page_sns:
        return _paged_response([], page, limit, total)

    sn_order = {sn: i for i, sn in enumerate(page_sns)}
    raw_docs = await mongo.devices.find({"$and": [query, {"sn": {"$in": page_sns}}]}).to_list(len(page_sns))
    docs = sorted(raw_docs, key=lambda d: sn_order.get(str(d.get("sn")), len(page_sns)))
    if not docs:
        return _paged_response([], page, limit, total)
    user_oids = []
    seen_user_ids: set[str] = set()
    for doc in docs:
        oid = _to_oid(doc.get("user_id"))
        if not oid:
            continue
        key = str(oid)
        if key in seen_user_ids:
            continue
        seen_user_ids.add(key)
        user_oids.append(oid)

    users_by_id = await _load_users_map(mongo, user_oids)
    items = []
    for doc in docs:
        user_doc = None
        user_oid = _to_oid(doc.get("user_id"))
        if user_oid:
            user_doc = users_by_id.get(str(user_oid))
        if user_doc:
            raw_name = (user_doc.get("name") or "").strip()
            email = user_doc.get("email") or ""
            assigned_user_name = raw_name or (email.split("@")[0] if "@" in email else email) or None
            assigned_user_id = str(user_oid) if user_oid else None
        else:
            assigned_user_name = None
            assigned_user_id = None

        items.append(
            _device_row(
                doc,
                latest_by_sn.get(str(doc.get("sn"))),
                assigned_user_id=assigned_user_id,
                assigned_user_name=assigned_user_name,
                price=price_val,
                currency=curr_val,
            )
        )

    return _paged_response(items, page, limit, total)


async def _enrich_admin_devices(account, mongo: MongoService) -> List[dict]:
    """
    Build an admin / super user facing device list purely from Mongo.

    This keeps GET /api/devices stable even if CityTag is down, because it only relies on:
    - mongo.devices (binding/name/client/region/user assignment)
    - mongo.locations (latest timestamp -> status + dataRetrievalTime)
    - mongo.accounts (assigned user display name, filtered by role="user")

    `account` is an AdminInDB or SuperUserInDB; the fleet scope is derived from it.
    """
    logger.info("enrich_admin_devices started account=%s", account.email)
    pricing = await mongo.get_pricing()
    price_val = pricing.get("price", 0.0)
    curr_val = pricing.get("currency", "PKR")

    docs = await mongo.devices.find(_fleet_base_query(account)).to_list(None)
    if not docs:
        return []

    sns = [str(d.get("sn")) for d in docs if d.get("sn")]
    sns_set = set(sns)

    # Latest location per SN via aggregation to avoid N+1 queries
    latest_by_sn: dict[str, dict] = {}
    if sns_set:
        pipeline = [
            {"$match": {"sn": {"$in": list(sns_set)}}},
        ]
        async for row in mongo.db["latestLocation"].aggregate(pipeline):
            latest_by_sn[str(row["sn"])] = {
                "timestamp": row.get("timestamps"),
                "landmark": row.get("landmark"),
                "lat": row.get("lat"),
                "lng": row.get("long"),
            }

    # Prefetch users referenced by device.user_id
    user_oids: list[ObjectId] = []
    for d in docs:
        oid = _to_oid(d.get("user_id"))
        if oid:
            user_oids.append(oid)
    user_oids = list({str(o): o for o in user_oids}.values())  # de-dupe preserving values

    users_by_id: dict[str, dict] = {}
    if user_oids:
        async for user_doc in mongo.accounts.find({"_id": {"$in": user_oids}, "role": "user"}):
            users_by_id[str(user_doc["_id"])] = user_doc

    def resolve_user_display(user_oid) -> tuple[str | None, str | None]:
        oid = _to_oid(user_oid)
        if not oid:
            return None, None
        user_doc = users_by_id.get(str(oid))
        if not user_doc:
            return str(oid), None
        name = (user_doc.get("name") or "").strip()
        email = user_doc.get("email") or ""
        display = name or (email.split("@")[0] if "@" in email else email) or None
        return str(oid), display

    result: list[dict] = []
    for doc in docs:
        device_sn = doc.get("sn")
        if not device_sn:
            continue

        loc_info = latest_by_sn.get(str(device_sn), {}) if latest_by_sn else {}
        latest_ts = loc_info.get("timestamp")
        data_retrieval_time = _fmt_dt(latest_ts) if latest_ts else None
        device_status = _get_device_status(latest_ts) if latest_ts else "offline"
        landmark = loc_info.get("landmark") or doc.get("landmark") or doc.get("lastLocation") or None
        lat = loc_info.get("lat") if loc_info.get("lat") is not None else doc.get("lat")
        lng = loc_info.get("lng") if loc_info.get("lng") is not None else doc.get("lng")

        assigned_user_id, assigned_user_name = resolve_user_display(doc.get("user_id"))

        # DevicesTable expects these keys for sorting/filtering/rendering.
        # Keep `name` faithful to Mongo (it can legitimately be empty), so `assigned_name`
        # can still be displayed by the frontend when `name` is stale/blank.
        device_name = doc.get("name", "") or ""
        assigned_name = (
            doc.get("assigned_name")
            or (device_name if device_name and device_name != device_sn else None)
            or device_sn
        )

        result.append({
            "sn": device_sn,
            "local_id": str(doc.get("_id")),
            "name": device_name,
            "assigned_name": assigned_name,
            "client": doc.get("client") or None,
            "category": doc.get("category") or None,
            "status": device_status,
            "assigned_user_name": assigned_user_name,
            "assigned_user_id": assigned_user_id,
            # Frontend legacy alias (used by dashboard pages).
            "assignedUser": assigned_user_name,
            "superuser_id": str(doc.get("superuser_id")) if doc.get("superuser_id") else None,
            "dataRetrievalTime": data_retrieval_time,
            "landmark": landmark,
            "lastLocation": landmark,
            "lat": lat,
            "lng": lng,
            "bindTime": _fmt_dt(doc.get("bound_at")),
            "region": doc.get("region") or None,
            "zone":   doc.get("zone")   or None,
            "fence_zone_ids": doc.get("fence_zone_ids") or [],

            # Optional legacy fields that old admin enrichment included.
            "local_only": bool(doc.get("local_only")) if doc.get("local_only") is not None else None,
            "datapoint_count": doc.get("datapoint_count", 0),
            "last_seen": doc.get("last_seen") or doc.get("lastSeen") or None,
            "first_seen": doc.get("first_seen") or None,
            "mac": doc.get("mac") or None,
            "price": price_val,
            "currency": curr_val,
        })

    logger.info("enrich_admin_devices completed account=%s result_count=%s", account.email, len(result))
    return result


@router.get("/devices")
async def list_user_devices(
    account: Annotated[Union[AdminInDB, UserInDB], Depends(get_current_account)],
    mongo: Annotated[MongoService, Depends(get_mongo_service)],
    page: Optional[int] = Query(default=None, ge=1),
    limit: Optional[int] = Query(default=None, ge=1, le=500),
    search: Optional[str] = Query(default=None, max_length=200),
    status: Optional[str] = Query(default="all", pattern="^(all|online|offline|assigned|unassigned)$"),
    device_type: Optional[str] = Query(default=None, pattern="^(locator|sticker)$"),
    search_scope: Optional[str] = Query(default=None, pattern="^(sn_name)$"),
) -> List[dict] | dict:
    """
    Return devices for the logged-in account.
    - User: only their assigned devices, fully enriched for DevicesTable.
    - Admin: enriched list for DevicesTable (Mongo-backed; no CityTag calls).
    Supports optional ?device_type=locator|sticker to filter by SN pattern.
    """
    logger.info("list_user_devices started account_email=%s", account.email)

    if page is not None and limit is not None:
        try:
            return await _list_devices_page(
                account,
                mongo,
                page,
                limit,
                search=search,
                status_filter=status or "all",
                device_type=device_type,
                search_scope=search_scope,
            )
        except Exception as err:
            logger.exception("list_user_devices paged failed account_email=%s page=%s limit=%s", account.email, page, limit)
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to load devices: {str(err)}")

    if isinstance(account, UserInDB):
        ids = account.devices
        if not ids:
            return []
        docs = await mongo.devices.find({"_id": {"$in": ids}}).to_list(None)
        result = []
        for doc in docs:
            enriched = await _enrich_device(doc, account, mongo)
            result.append(enriched)
        logger.info("list_user_devices completed account_email=%s count=%s", account.email, len(result))
        return result

    # Admin path — enriched list for the admin's devices
    result = await _enrich_admin_devices(account, mongo)
    logger.info("list_user_devices completed admin_email=%s count=%s", account.email, len(result))
    return result


class BindDeviceRequest(BaseModel):
    sn: str
    identifier: Optional[str] = None  # optional; JWT current_account can be used when not targeting another user
    name: Optional[str] = None       # label shown in table; stamped on device doc at bind time
    client: Optional[str] = None     # optional client/company name
    user_id: Optional[str] = None    # admin-only: assign to a specific user
    category: Optional[str] = None   # device category e.g. "car", "wallet", "bag"


class UpdateOwnDeviceRequest(BaseModel):
    name: Optional[str] = None
    client: Optional[str] = None
    category: Optional[str] = None


class UpdateDeviceRequest(BaseModel):
    name: Optional[str] = None
    client: Optional[str] = None
    region: Optional[str] = None
    category: Optional[str] = None
    zone: Optional[str] = None
    add_zone: Optional[str] = None
    remove_zone: Optional[str] = None
    price: Optional[float] = None
    currency: Optional[str] = None


@router.post("/devices")
async def bind_device(
    payload: BindDeviceRequest,
    current_account: Annotated[Union[AdminInDB, UserInDB], Depends(get_current_account)],
    mongo: Annotated[MongoService, Depends(get_mongo_service)],
):
    """
    Bind a device to a user.

    Regular user path: device must exist and be unassigned (or already theirs).
      - name and client from the request are stamped on the device doc.
      - user is auto-linked to the device's admin if not already linked.

    Admin-initiated path: pass user_id to assign an unbound device to a
      specific user under the same admin. name/client are optional stamps.
    """
    try:
        logger.info(
            "bind_device route started actor=%s sn=%s target_identifier=%s target_user_id=%s",
            current_account.email,
            payload.sn,
            payload.identifier,
            payload.user_id,
        )
        response = await bind_device_service(
            current_account=current_account,
            sn=payload.sn,
            identifier=payload.identifier,
            user_id=payload.user_id,
            name=payload.name,
            client=payload.client,
            category=payload.category,
            mongo=mongo,
        )
        logger.info("bind_device route completed actor=%s sn=%s", current_account.email, payload.sn)
        return response

    except HTTPException:
        raise
    except Exception as err:
        logger.exception("bind_device route failed actor=%s sn=%s", current_account.email, payload.sn)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal error: {str(err)}",
        )


@router.get("/devices/available")
async def list_available_devices(
    account: Annotated[Union[AdminInDB, UserInDB], Depends(get_current_account)],
    mongo: Annotated[MongoService, Depends(get_mongo_service)],
) -> List[dict]:
    """
    Return unbound devices the current admin / super user can bind (dropdown
    source for the bind modal). Fleet accounts only: regular users bind by
    typing an exact SN (see GET /devices/{sn}/check) rather than browsing a full
    device list, so this endpoint would otherwise let a user enumerate every
    unbound device in the system.
    """
    if not _is_fleet_account(account):
        raise HTTPException(status_code=403, detail="Admin access required")

    query = {**_fleet_base_query(account), "user_id": None}
    docs = await mongo.devices.find(query).to_list(None)

    return [
        {
            "sn":     d.get("sn"),
            "name":   d.get("name") or "",
            "client": d.get("client") or "",
        }
        for d in docs
        if d.get("sn")
    ]


@router.get("/devices/validate/{sn}")
async def validate_device_sn(
    sn: str,
    mongo: Annotated[MongoService, Depends(get_mongo_service)],
) -> dict:
    """
    Public SN validation — no authentication required.
    Returns whether a device with the given serial number exists in the platform.
    """
    sn = (sn or "").strip()
    if not sn:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Device SN is required")

    doc = await mongo.devices.find_one({"sn": sn}, {"sn": 1})
    return {"sn": sn, "exists": doc is not None}


@router.get("/devices/{sn}/check")
async def check_device_available(
    sn: str,
    account: Annotated[Union[AdminInDB, UserInDB], Depends(get_current_account)],
    mongo: Annotated[MongoService, Depends(get_mongo_service)],
) -> dict:
    """
    Lightweight SN lookup for the user bind flow's search input. Confirms
    whether a single, exact SN exists and is bindable without exposing the
    surrounding device list — a user can only ever check one SN at a time.
    """
    sn = (sn or "").strip()
    doc = await mongo.devices.find_one({"sn": sn}, {"sn": 1, "user_id": 1, "name": 1})
    if not doc:
        return {"sn": sn, "exists": False, "available": False, "name": None}

    is_bound = bool(doc.get("user_id"))
    is_mine = is_bound and str(doc.get("user_id")) == str(account.id)
    return {
        "sn":        doc.get("sn"),
        "exists":    True,
        "available": (not is_bound) or is_mine,
        "name":      doc.get("name") if (not is_bound or is_mine) else None,
    }


@router.get("/devices/summary")
async def get_devices_summary(
    account: Annotated[Union[AdminInDB, UserInDB], Depends(get_current_account)],
    mongo: Annotated[MongoService, Depends(get_mongo_service)],
) -> dict:
    """
    Return lightweight count stats for the account — no device documents returned.
    Used by Dashboard cards to avoid loading all devices into the frontend.
    """
    if isinstance(account, UserInDB):
        ids = list(account.devices or [])
        if not ids:
            return {
                "total": 0, "assigned": 0, "locators": 0, "stickers": 0,
                "online": 0, "offline": 0, "weekly_new_locators": 0, "weekly_new_stickers": 0,
            }
        docs = await mongo.devices.find(
            {"_id": {"$in": ids}}, {"sn": 1, "bound_at": 1, "user_id": 1},
        ).to_list(len(ids))
    else:
        docs = await mongo.devices.find(
            _fleet_base_query(account), {"sn": 1, "bound_at": 1, "user_id": 1},
        ).to_list(None)

    sns = [str(d.get("sn")) for d in docs if d.get("sn")]
    sticker_re = re.compile(r"^\d+$")
    locator_sns = [s for s in sns if not sticker_re.match(s)]
    sticker_sns = [s for s in sns if sticker_re.match(s)]

    # Online count — latest location within 30 minutes
    online = 0
    if sns:
        pipeline = [
            {"$match": {"sn": {"$in": sns}}},
            {"$sort": {"timestamps": -1}},
            {"$group": {"_id": "$sn", "ts": {"$first": "$timestamps"}}},
        ]
        threshold = datetime.utcnow() - timedelta(minutes=ONLINE_THRESHOLD_MINUTES)
        async for row in mongo.db["latestLocation"].aggregate(pipeline):
            ts = row.get("ts")
            if ts and isinstance(ts, datetime):
                if ts.tzinfo is not None:
                    ts = ts.replace(tzinfo=None)
                if ts >= threshold:
                    online += 1

    # Weekly new binds
    week_ago = datetime.utcnow() - timedelta(days=7)
    weekly_new_locators = sum(
        1 for d in docs
        if str(d.get("sn") or "") in set(locator_sns)
        and d.get("bound_at") and isinstance(d["bound_at"], datetime)
        and d["bound_at"] >= week_ago
    )
    weekly_new_stickers = sum(
        1 for d in docs
        if str(d.get("sn") or "") in set(sticker_sns)
        and d.get("bound_at") and isinstance(d["bound_at"], datetime)
        and d["bound_at"] >= week_ago
    )

    total = len(sns)
    if isinstance(account, UserInDB):
        assigned = total
    else:
        assigned = sum(1 for d in docs if d.get("user_id") is not None)

    return {
        "total": total,
        "assigned": assigned,
        "locators": len(locator_sns),
        "stickers": len(sticker_sns),
        "online": online,
        "offline": total - online,
        "weekly_new_locators": weekly_new_locators,
        "weekly_new_stickers": weekly_new_stickers,
    }


@router.get("/devices/{sn}")
async def get_device_by_sn(
    sn: str,
    account: Annotated[Union[AdminInDB, UserInDB], Depends(get_current_account)],
    mongo: Annotated[MongoService, Depends(get_mongo_service)],
) -> dict:
    """Return a single device row by SN, enriched the same way as the list endpoint."""
    doc = await mongo.devices.find_one({"sn": sn})
    if not doc:
        raise HTTPException(status_code=404, detail="Device not found")

    # Access check
    if isinstance(account, UserInDB):
        if _to_oid(doc.get("_id")) not in (account.devices or []):
            raise HTTPException(status_code=403, detail="Device not assigned to you")
    elif not _owns_device_doc(account, doc):
        raise HTTPException(status_code=403, detail="Device not in your fleet")

    latest_ts_map = await _load_latest_location_map(mongo, [sn])
    latest_ts = latest_ts_map.get(sn)

    assigned_user_name = None
    assigned_user_id = None
    user_oid = _to_oid(doc.get("user_id"))
    if user_oid:
        user_doc = await mongo.accounts.find_one({"_id": user_oid, "role": "user"})
        if user_doc:
            raw_name = (user_doc.get("name") or "").strip()
            email = user_doc.get("email") or ""
            assigned_user_name = raw_name or (email.split("@")[0] if "@" in email else email) or None
            assigned_user_id = str(user_oid)

    pricing = await mongo.get_pricing()
    price_val = pricing.get("price", 0.0)
    curr_val = pricing.get("currency", "PKR")

    return _device_row(
        doc,
        latest_ts,
        assigned_user_id=assigned_user_id,
        assigned_user_name=assigned_user_name,
        price=price_val,
        currency=curr_val,
    )


@router.delete("/devices/{sn}")
async def unbind_device(
    sn: str,
    current_account: Annotated[Union[AdminInDB, UserInDB], Depends(get_current_account)],
    mongo: Annotated[MongoService, Depends(get_mongo_service)],
):
    """Unassign a device from the current user."""
    try:
        logger.info("unbind_device route started actor=%s sn=%s", current_account.email, sn)
        response = await unbind_device_service(
            current_account=current_account,
            sn=sn,
            mongo=mongo,
        )
        logger.info("unbind_device route completed actor=%s sn=%s", current_account.email, sn)
        return response

    except HTTPException:
        raise
    except Exception as err:
        logger.exception("unbind_device route failed actor=%s sn=%s", current_account.email, sn)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(err),
        )


async def _update_device_for_account(
    current_account: Union[AdminInDB, UserInDB],
    sn: str,
    payload: UpdateDeviceRequest,
    mongo: MongoService,
):
    is_fleet = _is_fleet_account(current_account)
    is_admin = is_fleet  # region / fence-zone edits: allowed for admins and super users

    if not is_fleet and any([
        payload.region is not None,
        payload.zone is not None,
        payload.add_zone is not None,
        payload.remove_zone is not None,
    ]):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins or super users may update region or fence zone fields",
        )

    device = await mongo.get_device_by_sn(sn)
    if not device:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found")

    if is_fleet:
        if isinstance(current_account, SuperUserInDB):
            if str(device.superuser_id or "") != str(current_account.id):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Device not in your fleet")
        elif str(device.admin_id) != str(current_account.id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Device not owned by this admin")
    else:
        if not device.user_id or str(device.user_id) != str(current_account.id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This device is not assigned to you")

    updated = await mongo.update_device(
        sn,
        name=payload.name.strip() if payload.name is not None else None,
        client=payload.client.strip() if payload.client is not None else None,
        region=payload.region.strip() if payload.region is not None and is_admin else None,
        category=payload.category.strip() if payload.category is not None else None,
    )
    if not updated:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to update device")

    if is_admin:
        if payload.zone is not None:
            zone_val = payload.zone.strip() or None
            await mongo.devices.update_one({"sn": sn}, {"$set": {"zone": zone_val}})

        if payload.add_zone:
            zone_val = payload.add_zone.strip()
            if zone_val:
                await mongo.devices.update_one({"sn": sn}, {"$addToSet": {"fence_zone_ids": zone_val}})

        if payload.remove_zone:
            zone_val = payload.remove_zone.strip()
            if zone_val:
                await mongo.devices.update_one({"sn": sn}, {"$pull": {"fence_zone_ids": zone_val}})

    refreshed = await mongo.get_device_by_sn(sn)
    dev_obj = refreshed or updated
    pricing = await mongo.get_pricing()
    return {
        "status": "ok",
        "device": {
            "id": str(dev_obj.id),
            "sn": dev_obj.sn,
            "name": dev_obj.name,
            "client": dev_obj.client,
            "region": dev_obj.region,
            "category": dev_obj.category,
            "zone": dev_obj.zone,
            "price": pricing.get("price", 0.0),
            "currency": pricing.get("currency", "PKR"),
        },
    }


@router.put("/devices/{sn}")
async def update_device(
    sn: str,
    payload: UpdateDeviceRequest,
    current_account: Annotated[Union[AdminInDB, UserInDB], Depends(get_current_account)],
    mongo: Annotated[MongoService, Depends(get_mongo_service)],
):
    """Update a device for both admins and users by checking the account role."""
    return await _update_device_for_account(current_account, sn, payload, mongo)

# DEVICE_NAME_IMPORT_API_V1
# Excel device-name import: preview is read-only; confirmation revalidates
# the uploaded workbook against current database state before every update.


def _device_name_import_is_owned(account, device_doc: dict) -> bool:
    """Check current device ownership for the authenticated account."""
    if isinstance(account, SuperUserInDB):
        return str(device_doc.get("superuser_id") or "") == str(account.id)

    if isinstance(account, AdminInDB):
        return str(device_doc.get("admin_id") or "") == str(account.id)

    if isinstance(account, UserInDB):
        return str(device_doc.get("user_id") or "") == str(account.id)

    return False



DEVICE_NAME_LOOKUP_BATCH_SIZE = 50
DEVICE_NAME_LOOKUP_MAX_CANDIDATES = 5000


async def _find_duplicate_device_name_keys(checks, mongo):
    """Find existing duplicate names with bounded queries.

    checks contains (admin_id, proposed_name, device_sn) tuples.
    ASCII checks are batched. Any batch returning non-ASCII candidate
    names falls back to the existing MongoDB method for that batch.
    """
    from bson import ObjectId

    unique_checks = list(dict.fromkeys(
        (str(admin_id), str(name).strip(), str(sn))
        for admin_id, name, sn in checks
        if admin_id and str(name or "").strip()
    ))

    duplicates = set()
    candidate_count = 0

    for offset in range(0, len(unique_checks), DEVICE_NAME_LOOKUP_BATCH_SIZE):
        batch = unique_checks[offset:offset + DEVICE_NAME_LOOKUP_BATCH_SIZE]

        # Preserve MongoDB's existing regex semantics for Unicode names.
        if any(not name.isascii() for _, name, _ in batch):
            for admin_id, name, sn in batch:
                if await mongo.is_device_name_taken(
                    admin_id, name, exclude_sn=sn
                ):
                    duplicates.add((admin_id, name, sn))
            continue

        clauses = []
        for admin_id, name, sn in batch:
            try:
                admin_oid = ObjectId(admin_id)
            except Exception as exc:
                raise HTTPException(
                    status_code=503,
                    detail="Device-name uniqueness could not be verified.",
                ) from exc

            clauses.append({
                "$and": [
                    {"admin_id": admin_oid},
                    {
                        "name": {
                            "$regex": f"^{re.escape(name)}$",
                            "$options": "i",
                        }
                    },
                    {"sn": {"$ne": sn}},
                ]
            })

        cursor = mongo.devices.find(
            {"$or": clauses},
            {"_id": 0, "admin_id": 1, "name": 1, "sn": 1},
        )
        candidates = await cursor.to_list(
            length=DEVICE_NAME_LOOKUP_MAX_CANDIDATES + 1
        )

        candidate_count += len(candidates)
        if candidate_count > DEVICE_NAME_LOOKUP_MAX_CANDIDATES:
            raise HTTPException(
                status_code=503,
                detail="Too many matching device-name records; retry with a smaller workbook.",
            )

        # MongoDB and Python regex engines can differ for Unicode case
        # folding. If any candidate is non-ASCII, repeat this batch using
        # the original MongoDB check rather than guessing.
        if any(
            not str(candidate.get("name") or "").isascii()
            for candidate in candidates
        ):
            for admin_id, name, sn in batch:
                if await mongo.is_device_name_taken(
                    admin_id, name, exclude_sn=sn
                ):
                    duplicates.add((admin_id, name, sn))
            continue

        for admin_id, name, sn in batch:
            pattern = re.compile(
                f"^{re.escape(name)}$",
                re.IGNORECASE,
            )
            if any(
                str(candidate.get("admin_id") or "") == admin_id
                and candidate.get("sn") != sn
                and pattern.fullmatch(str(candidate.get("name") or ""))
                for candidate in candidates
            ):
                duplicates.add((admin_id, name, sn))

    return duplicates


async def _prepare_device_name_import(content: bytes, account, mongo: MongoService):
    """Parse workbook and resolve proposed names against current device records."""
    try:
        parsed = parse_device_name_workbook(content)
    except ImportWorkbookError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    serials = list({
        row["device_sn"]
        for row in parsed["rows"]
        if row["status"] == "ready" and row["device_sn"]
    })

    # Group in MongoDB so the application receives at most one result per
    # serial, while retaining the count needed to detect duplicate records.
    documents = {}
    if serials:
        pipeline = [
            {"$match": {"sn": {"$in": serials}}},
            {
                "$group": {
                    "_id": "$sn",
                    "count": {"$sum": 1},
                    "device": {
                        "$first": {
                            "admin_id": "$admin_id",
                            "superuser_id": "$superuser_id",
                            "user_id": "$user_id",
                            "name": "$name",
                        }
                    },
                }
            },
        ]

        async for grouped in mongo.devices.aggregate(pipeline):
            serial = grouped.get("_id")
            if serial is None:
                continue

            documents[str(serial)] = {
                "count": int(grouped.get("count") or 0),
                "device": grouped.get("device") or {},
            }

    duplicate_checks = []
    for candidate_row in parsed["rows"]:
        if candidate_row["status"] != "ready":
            continue

        candidate_match = documents.get(candidate_row["device_sn"])
        if not candidate_match or candidate_match["count"] != 1:
            continue

        candidate_device = candidate_match["device"]
        if not _device_name_import_is_owned(account, candidate_device):
            continue

        candidate_admin_id = candidate_device.get("admin_id")
        candidate_name = str(candidate_row.get("name") or "").strip()

        if candidate_admin_id and candidate_name:
            duplicate_checks.append((
                str(candidate_admin_id),
                candidate_name,
                candidate_row["device_sn"],
            ))

    duplicate_name_keys = await _find_duplicate_device_name_keys(
        duplicate_checks, mongo
    )

    rows = []
    for original in parsed["rows"]:
        row = dict(original)

        if row["status"] != "ready":
            rows.append(row)
            continue

        match = documents.get(row["device_sn"])

        if not match:
            row.update(
                status="not_found",
                reason="No registered device matches this exact base serial.",
            )
        elif match["count"] != 1:
            row.update(
                status="ambiguous",
                reason="Multiple registered devices match this base serial.",
            )
        else:
            device = match["device"]

            if not _device_name_import_is_owned(account, device):
                row.update(
                    status="not_owned",
                    reason="This device is not owned by or assigned to your account.",
                )
            else:
                clean_name = str(row["name"] or "").strip()
                admin_id = device.get("admin_id")

                # Preserve the application's existing uniqueness scope:
                # case-insensitive, trimmed names within the same admin.
                if admin_id and (
                    str(admin_id),
                    clean_name,
                    row["device_sn"],
                ) in duplicate_name_keys:
                    row.update(
                        status="duplicate_name",
                        reason=(
                            "Another device under the same admin already uses "
                            "this display name (case-insensitive)."
                        ),
                    )
                else:
                    row.update(
                        status="ready",
                        reason=None,
                        current_name=str(device.get("name") or ""),
                    )

                # Internal-only scope used to detect duplicate proposed names
                # in this workbook. It is removed before returning the result.
                row["_name_scope"] = str(admin_id) if admin_id else None

        rows.append(row)

    # Two rows in one workbook must not introduce the same name under the
    # same admin. Compare trimmed names case-insensitively, just like Mongo.
    proposed_names = {}
    for row in rows:
        if row["status"] != "ready":
            continue

        scope = row.get("_name_scope")
        clean_name = str(row.get("name") or "").strip()

        if scope and clean_name:
            key = (scope, clean_name.casefold())
            proposed_names.setdefault(key, []).append(row)

    for matching_rows in proposed_names.values():
        if len(matching_rows) > 1:
            for row in matching_rows:
                row.update(
                    status="duplicate_name",
                    reason=(
                        "The workbook contains the same proposed display name "
                        "more than once for devices under the same admin."
                    ),
                )

    for row in rows:
        row.pop("_name_scope", None)

    counts = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1

    parsed["rows"] = rows
    parsed["ready"] = counts.get("ready", 0)
    parsed["invalid"] = counts.get("invalid", 0)
    parsed["duplicate"] = counts.get("duplicate", 0)
    parsed["duplicate_name"] = counts.get("duplicate_name", 0)
    parsed["ambiguous"] = counts.get("ambiguous", 0)
    parsed["not_found"] = counts.get("not_found", 0)
    parsed["not_owned"] = counts.get("not_owned", 0)
    parsed["total_rows"] = len(rows)
    return parsed


async def _read_device_name_import_upload(upload: UploadFile) -> bytes:
    """Read at most the configured workbook limit plus one byte."""
    try:
        content = await upload.read(MAX_WORKBOOK_BYTES + 1)
    finally:
        await upload.close()

    if not content:
        raise HTTPException(status_code=400, detail="The uploaded workbook is empty.")

    if len(content) > MAX_WORKBOOK_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Workbook exceeds the 10 MiB upload limit.",
        )

    return content


@router.post("/devices/import-names/preview")
async def preview_device_name_import(
    file: UploadFile = File(...),
    current_account=Depends(get_current_account),
    mongo: MongoService = Depends(get_mongo_service),
):
    """
    Validate an XLSX and preview exact device matches.
    This endpoint never changes database records.
    """
    content = await _read_device_name_import_upload(file)
    result = await _prepare_device_name_import(content, current_account, mongo)

    logger.info(
        "device_name_import_preview account=%s total=%s ready=%s",
        getattr(current_account, "id", None),
        result["total_rows"],
        result["ready"],
    )
    return result


async def _apply_device_name_import_update(
    account,
    device_sn: str,
    name: str,
    mongo: MongoService,
) -> bool:
    """Atomically update only name while the device is still owned by account."""
    if isinstance(account, SuperUserInDB):
        owner_field = "superuser_id"
    elif isinstance(account, AdminInDB):
        owner_field = "admin_id"
    elif isinstance(account, UserInDB):
        owner_field = "user_id"
    else:
        raise HTTPException(
            status_code=403,
            detail="Unsupported account type for device-name import.",
        )

    account_id = getattr(account, "id", None)
    if account_id is None:
        raise HTTPException(
            status_code=403,
            detail="Account identifier is unavailable.",
        )

    try:
        owner_id = (
            account_id
            if isinstance(account_id, ObjectId)
            else ObjectId(str(account_id))
        )
    except Exception as exc:
        raise HTTPException(
            status_code=403,
            detail="Account identifier is invalid.",
        ) from exc

    result = await mongo.devices.update_one(
        {
            "sn": device_sn,
            owner_field: owner_id,
        },
        {
            "$set": {"name": name.strip()},
        },
    )

    # matched_count remains 1 when the name was already identical.
    if getattr(result, "matched_count", 0) != 1:
        raise HTTPException(
            status_code=409,
            detail=(
                "Device was not updated because it no longer matches "
                "the authenticated account's ownership."
            ),
        )

    return True


@router.post("/devices/import-names/confirm")
async def confirm_device_name_import(
    file: UploadFile = File(...),
    current_account=Depends(get_current_account),
    mongo: MongoService = Depends(get_mongo_service),
):
    """
    Re-parse and revalidate the uploaded workbook, then update only device.name.
    Each database write atomically checks the current ownership field.
    """
    content = await _read_device_name_import_upload(file)
    result = await _prepare_device_name_import(content, current_account, mongo)

    updated_count = 0
    failed_count = 0
    final_rows = []

    for row in result["rows"]:
        output = dict(row)

        if row["status"] != "ready":
            final_rows.append(output)
            continue

        try:
            await _apply_device_name_import_update(
                current_account,
                row["device_sn"],
                row["name"],
                mongo,
            )
            output.update(status="updated", reason=None)
            updated_count += 1

        except HTTPException as exc:
            output.update(
                status="failed",
                reason=f"Update rejected ({exc.status_code}): {exc.detail}",
            )
            failed_count += 1

        except Exception:
            logger.exception(
                "device_name_import_row_failed account=%s row=%s sn=%s",
                getattr(current_account, "id", None),
                row["row_number"],
                row["device_sn"],
            )
            output.update(
                status="failed",
                reason="Unexpected error while updating this device.",
            )
            failed_count += 1

        final_rows.append(output)

    result["rows"] = final_rows
    result["ready"] = 0
    result["updated"] = updated_count
    result["failed"] = failed_count

    logger.info(
        "device_name_import_confirm account=%s updated=%s failed=%s",
        getattr(current_account, "id", None),
        updated_count,
        failed_count,
    )
    return result
