# Collects the data for every PDF/Excel report.

import os
import re
from datetime import date, timedelta

from flask import current_app

from app.utils.timezone import ph_now, ph_today
from app.utils.stock_labels import stock_log_label

from app.extensions import db
from app.models.barangay import Barangay
from app.models.allocation import AllocationRecord
from app.models.validation import DistributionRecord
from app.models.disaster_event import DisasterEvent
from app.models.barangay_status import BarangayDisasterStatus
from app.models.barangay_report import BarangayReport

from app.routes.pswdo import (
    TARGET_LGUS, DISPATCH_STATUS_LABELS,
    _load_warehouses, _lgu_burn_rate, _stock_recommendations,
    _relief_summary, _full_stock_movements,
)
from app.utils.roles import ROLE_LABELS


# The official name forms of a municipality (e.g. 'Urdaneta City' -> 'City of Urdaneta').
def lgu_names(lgu):
    name = (lgu or "").strip()
    lowered = name.lower()
    if lowered.endswith(" city"):
        return f"City of {name[:-5]}", "City"
    if lowered.startswith("city of "):
        return name, "City"
    return f"Municipality of {name}", "Municipal"


PROVINCE_SEAL = "img/province-seal.png"
LGU_LOGOS = {
    "Urdaneta City": "img/lgu/urdaneta.png",
    "Santa Barbara": "img/lgu/santa-barbara.png",
    "Calasiao": "img/lgu/calasiao.png",
}


# Which official seals go on the left and right of the letterhead.
def _seals(lgu=None):
    logo = LGU_LOGOS.get(lgu) if lgu else None
    if logo:
        return {"logo_left": logo, "logo_right": PROVINCE_SEAL}
    return {"logo_left": PROVINCE_SEAL, "logo_right": None}


# Turns a name into a simple file-name form (e.g. 'Santa Barbara' -> 'santa-barbara').
def _slug(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


# Finds a barangay's own seal image, if one exists in the app's files.
def barangay_logo(barangay):
    rel = f"img/barangay/{_slug(barangay.city_municipality)}/{_slug(barangay.barangay_name)}.png"
    return rel if os.path.exists(os.path.join(current_app.static_folder, *rel.split("/"))) else None


# The seals for a barangay letterhead (barangay seal + municipal seal).
def _barangay_seals(barangay):
    logo = barangay_logo(barangay)
    if logo:
        return {"logo_left": logo, "logo_right": LGU_LOGOS.get(barangay.city_municipality) or PROVINCE_SEAL}
    return _seals(barangay.city_municipality)


# The blank 'Prepared By' signature line.
def _preparer(user, fallback_position):
    return {"label": "Prepared By", "name": "", "position": "Signature over Printed Name"}


# Builds the report letterhead: 'Republic of the Philippines', province, municipality/barangay,
# the office name, seals and signature lines.
def build_letterhead(user=None, barangay=None):
    lines = ["Republic of the Philippines", "Province of Pangasinan"]
    if barangay is not None:
        lgu_line, _ = lgu_names(barangay.city_municipality)
        lines += [lgu_line, f"Barangay {barangay.barangay_name}"]
        return {
            "lines": lines,
            "office": "Office of the Punong Barangay",
            "place": f"Brgy. {barangay.barangay_name}, {barangay.city_municipality}",
            **_barangay_seals(barangay),
            "signatories": [
                _preparer(user, "Barangay Secretary"),
                {"label": "Approved By", "name": "", "position": "Punong Barangay"},
            ],
        }
    office = getattr(user, "office", None) if user else None
    if user and user.role == "cswdo_admin" and office and office.area_covered:
        lgu_line, kind = lgu_names(office.area_covered)
        lines.append(lgu_line)
        return {
            "lines": lines,
            "office": f"{kind} Social Welfare and Development Office",
            "place": office.area_covered,
            **_seals(office.area_covered),
            "signatories": [
                _preparer(user, f"{kind} Social Welfare Staff"),
                {"label": "Noted By", "name": "", "position": f"{kind} Social Welfare and Development Officer"},
                {"label": "Approved By", "name": "", "position": f"{kind} Mayor"},
            ],
        }
    return {
        "lines": lines,
        "office": "Provincial Social Welfare and Development Office",
        "place": "Province of Pangasinan",
        **_seals(),
        "signatories": [
            _preparer(user, "PSWDO Staff"),
            {"label": "Noted By", "name": "", "position": "Provincial Social Welfare and Development Officer"},
            {"label": "Approved By", "name": "", "position": "Provincial Governor"},
        ],
    }


REPORT_TYPES = {
    "relief_requests": {
        "title": "Barangay Reports",
        "description": "All barangay reports submitted, with impact figures, model estimate, and allocation status.",
        "icon": "clipboard",
    },
    "distribution": {
        "title": "Deliveries Report",
        "description": "Complete history of all food pack deliveries per warehouse and destination.",
        "icon": "truck",
    },
    "warehouse_inventory": {
        "title": "Warehouse Inventory Report",
        "description": "Current inventory levels, remaining capacity, and low-stock items per warehouse.",
        "icon": "building",
    },
    "stock_movement": {
        "title": "Stock Movement Report",
        "description": "All incoming, outgoing stock movements and inter-warehouse transfers.",
        "icon": "package",
    },
    "municipality_summary": {
        "title": "Municipality Summary Report",
        "description": "Relief operations summary per municipality - families, requests, delivery status.",
        "icon": "map",
    },
    "typhoon_summary": {
        "title": "Typhoon Event Summary",
        "description": "Full operational summary for a single typhoon event from start to close.",
        "icon": "cloud-lightning",
    },
    "analytics": {
        "title": "Predictive Analytics Report",
        "description": "Typhoon forecast per municipality - projected need, recommended stockpile, and stock held vs. shortfall.",
        "icon": "trending-up",
    },
    "stockpile_allocation": {
        "title": "Barangay Stockpile Allocation Report",
        "description": "Each barangay's current stock, projected need for the chosen period, recommended stockpile, packs to give, and other-disasters reserve.",
        "icon": "shield",
    },
}

# How many months ahead the Stockpile Allocation report forecasts (same as the Barangay Breakdown default).
STOCKPILE_HORIZON_MONTHS = 12


# Formats a date for reports (e.g. October 23, 2026).
def _fmt_date(d):
    return d.strftime("%b %d, %Y") if d else "-"


# Which filters each report really uses, shown in the report page's header.
# 'event' = typhoon event, 'date' = start and end date, 'municipality' = PSWDO only.
# A report with no 'date' covers a fixed period (current snapshot, forecast or the event itself).
REPORT_FILTERS = {
    "relief_requests": ("event", "date"),
    "distribution": ("event", "date"),
    "warehouse_inventory": ("municipality",),
    "stock_movement": ("municipality", "date"),
    "municipality_summary": ("event", "date"),
    "typhoon_summary": ("event",),
    "analytics": ("municipality", "date"),
    "stockpile_allocation": ("date",),
}
BARANGAY_REPORT_FILTERS = {
    "damage_reports": ("event", "date"),
    "relief_deliveries": ("event", "date"),
    "stock_movements": ("event", "date"),
}


# Reads a date written like 2026-10-23 (None if empty or not a real date).
def _parse_iso_date(raw):
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


# Reads the date part of the filters: a start date and/or an end date (both included).
# Reports saved before this filter existed may carry 'month' or 'last N days' instead.
def _resolve_period(args):
    date_from = _parse_iso_date(args.get("date_from"))
    date_to = _parse_iso_date(args.get("date_to"))
    if not (date_from or date_to):
        try:
            year, month = (int(p) for p in (args.get("month") or "").split("-"))
            date_from = date(year, month, 1)
            date_to = (date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)) - timedelta(days=1)
        except (TypeError, ValueError):
            days = args.get("days", type=int)
            if days in (7, 30, 90):
                date_from = ph_today() - timedelta(days=days)
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from  # Picked backwards: swap them.

    if date_from and date_to:
        label = f"{_fmt_date(date_from)} to {_fmt_date(date_to)}"
    elif date_from:
        label = f"{_fmt_date(date_from)} to Present"
    elif date_to:
        label = f"Start to {_fmt_date(date_to)}"
    else:
        label = "All Dates"
    iso_from = date_from.isoformat() if date_from else ""
    iso_to = date_to.isoformat() if date_to else ""
    return {
        "date_from": iso_from,
        "date_to": iso_to,
        "start_date": date_from or date.min,
        "end_date": date_to + timedelta(days=1) if date_to else None,  # Exclusive: the whole end day counts.
        "period_label": label,
        "query": {"date_from": iso_from, "date_to": iso_to},
    }


# Reads all report filters (event, municipality, start/end date) and works out the date range.
def resolve_filters(args):
    event_id = args.get("event_id", type=int)
    event = DisasterEvent.query.get(event_id) if event_id else None

    municipality = args.get("municipality", "all")
    if municipality not in TARGET_LGUS:
        municipality = "all"

    lgus = [municipality] if municipality != "all" else list(TARGET_LGUS)
    period = _resolve_period(args)

    return {
        "event": event,
        "event_id": event.event_id if event else None,
        "municipality": municipality,
        "lgus": lgus,
        **period,
        "query": {"event_id": event.event_id if event else "", "municipality": municipality, **period["query"]},
    }


# The typhoon events to pick from in a report's Event filter: real (non-reference) events
# that reached the given municipalities, newest first.
def report_event_options(lgus):
    return DisasterEvent.query.filter(
        DisasterEvent.is_reference.is_(False),
        db.or_(DisasterEvent.scope == "province", DisasterEvent.city_municipality.in_(lgus)),
    ).order_by(DisasterEvent.start_date.desc()).all()


# Applies the end date to a query column (nothing when no end date is picked).
def _before_end(q, column, filters):
    return q.filter(column < filters["end_date"]) if filters.get("end_date") else q


# Collects the data for the Relief Requests report (requests, quantities, statuses).
def _build_relief_requests(filters):
    q = BarangayReport.query.join(Barangay).filter(
        Barangay.city_municipality.in_(filters["lgus"]),
        BarangayReport.status != "draft",
        BarangayReport.submitted_at >= filters["start_date"],
    )
    q = _before_end(q, BarangayReport.submitted_at, filters)
    if filters["event_id"]:
        q = q.filter(BarangayReport.event_id == filters["event_id"])
    records = q.order_by(BarangayReport.submitted_at.desc()).all()

    rows = []
    for i, rep in enumerate(records, start=1):
        alloc = rep.allocation
        rows.append([
            i,
            rep.barangay.city_municipality,
            rep.ref,
            rep.barangay.barangay_name,
            rep.event.event_name if rep.event else "-",
            BARANGAY_REPORT_STATUS_LABELS.get(rep.status, rep.status.title()),
            rep.submitted_by_name,
            f"{rep.affected_families:,}",
            f"{rep.totally_damaged_houses:,}",
            f"{alloc.allocated_quantity:,}" if alloc else "-",
            _fmt_date(rep.reviewed_at or rep.submitted_at),
        ])
    return {
        "columns": [
            "#", "Municipality", "Report ID", "Barangay", "Typhoon Event", "Status",
            "Submitted By", "Affected Families", "Totally Damaged Houses",
            "Allocated Packs", "Last Updated",
        ],
        "rows": rows,
    }


# Collects the data for the Distribution report (deliveries to barangays).
def _build_distribution(filters):
    q = DistributionRecord.query.join(Barangay).filter(
        Barangay.city_municipality.in_(filters["lgus"]),
        DistributionRecord.distribution_date >= filters["start_date"],
    )
    q = _before_end(q, DistributionRecord.distribution_date, filters)
    if filters["event_id"]:
        q = q.join(AllocationRecord, DistributionRecord.allocation_id == AllocationRecord.allocation_id).filter(
            AllocationRecord.event_id == filters["event_id"]
        )
    records = q.order_by(DistributionRecord.distribution_date.desc()).all()

    rows = []
    for i, d in enumerate(records, start=1):
        fulfilling = d.allocation.fulfilling_office or d.allocation.office
        rows.append([
            i,
            f"D-{d.distribution_date.year}-{d.distribution_id:03d}",
            d.barangay.city_municipality,
            fulfilling.office_name if fulfilling else "-",
            f"{d.quantity_released:,}",
            _fmt_date(d.distribution_date),
            DISPATCH_STATUS_LABELS.get(d.dispatch_status, d.dispatch_status),
        ])
    return {
        "columns": ["#", "Distribution ID", "Municipality", "Warehouse", "Packs", "Date", "Status"],
        "rows": rows,
    }


# Collects the data for the Warehouse Inventory report (stock in each warehouse).
def _build_warehouse_inventory(filters):
    active_events = DisasterEvent.query.filter_by(status="active").order_by(
        DisasterEvent.start_date.desc()
    ).all()
    all_offices, warehouses, total_food_packs = _load_warehouses()
    if filters["municipality"] != "all":
        warehouses = [
            w for w in warehouses
            if w["office"].office_type == "pswdo" or w["office"].area_covered == filters["municipality"]
        ]

    rows = []
    for i, w in enumerate(warehouses, start=1):
        burn = _lgu_burn_rate(w["office"], active_events)
        days_left = round(w["food_pack_qty"] / burn, 0) if burn else None
        rows.append([
            i,
            w["office"].office_name,
            w["office"].area_covered,
            f"{w['food_pack_qty']:,}",
            f"{w['capacity']:,}",
            f"{w['pct']:.0f}%",
            w["health"],
            f"{int(days_left)} days" if days_left is not None else "-",
        ])
    return {
        "columns": ["#", "Warehouse", "Municipality", "Food Packs", "Capacity", "% Capacity", "Health", "Days Remaining"],
        "rows": rows,
    }


# Collects the data for the Stock Movement report (stock in and out).
def _build_stock_movement(filters):
    all_offices, _, _ = _load_warehouses()
    if filters["municipality"] != "all":
        office_ids = [
            o.office_id for o in all_offices
            if o.office_type == "pswdo" or o.area_covered == filters["municipality"]
        ]
    else:
        office_ids = [o.office_id for o in all_offices]

    end = filters.get("end_date")
    movements = [
        m for m in _full_stock_movements(office_ids)
        if m["when"] and m["when"] >= filters["start_date"] and (end is None or m["when"] < end)
    ]

    rows = []
    for i, m in enumerate(movements, start=1):
        rows.append([
            i, m["office_name"], m["direction"], f"{m['qty']:+,}", m["context"], _fmt_date(m["when"]),
        ])
    return {
        "columns": ["#", "Warehouse", "Direction", "Quantity", "Context", "Date"],
        "rows": rows,
    }


# Collects the data for the Municipality Summary report (affected families and food packs
# per municipality). Every column follows the same Event and date filters.
def _build_municipality_summary(filters):
    rows = []
    for i, lgu in enumerate(filters["lgus"], start=1):
        barangay_ids = [b.barangay_id for b in Barangay.query.filter_by(city_municipality=lgu).all()]

        # Affected families = sum of the barangay reports (not drafts or declined ones).
        fam_q = db.session.query(db.func.sum(BarangayReport.affected_families)).filter(
            BarangayReport.barangay_id.in_(barangay_ids),
            BarangayReport.status.notin_(("draft", "declined")),
            BarangayReport.submitted_at >= filters["start_date"],
        )
        fam_q = _before_end(fam_q, BarangayReport.submitted_at, filters)

        # Relief requests (allocations) made in the period, with the packs delivered for them.
        alloc_q = AllocationRecord.query.filter(
            AllocationRecord.barangay_id.in_(barangay_ids),
            AllocationRecord.allocation_date >= filters["start_date"],
        )
        alloc_q = _before_end(alloc_q, AllocationRecord.allocation_date, filters)
        if filters["event_id"]:
            fam_q = fam_q.filter(BarangayReport.event_id == filters["event_id"])
            alloc_q = alloc_q.filter(AllocationRecord.event_id == filters["event_id"])
        allocations = alloc_q.all()
        affected_families = int(fam_q.scalar() or 0)

        requested = sum(a.predicted_quantity or 0 for a in allocations)
        released = int(db.session.query(db.func.sum(DistributionRecord.quantity_released)).filter(
            DistributionRecord.allocation_id.in_([a.allocation_id for a in allocations] or [0]),
            DistributionRecord.dispatch_status == "delivered",
        ).scalar() or 0)
        pct_delivered = round((released / requested) * 100) if requested else 0

        rows.append([
            i, lgu, f"{affected_families:,}", len(allocations),
            f"{requested:,}", f"{released:,}", f"{pct_delivered}%",
        ])
    return {
        "columns": ["#", "Municipality", "Affected Families", "Requests Submitted", "Packs Requested", "Packs Delivered", "% Delivered"],
        "rows": rows,
    }


# Collects the data for the Typhoon Event Summary report
# (key numbers for one disaster event).
def _build_typhoon_summary(filters):
    # This report is about one event: with none picked, use the latest one.
    if not filters["event"]:
        latest = next(iter(report_event_options(filters["lgus"])), None)
        if latest:
            filters["event"], filters["event_id"] = latest, latest.event_id
    event = filters["event"]
    if not event:
        return {
            "columns": ["Metric", "Value"], "rows": [],
            "notes": ["No disaster event on record for the selected filters."],
        }

    barangay_ids = [b.barangay_id for b in Barangay.query.filter(Barangay.city_municipality.in_(filters["lgus"])).all()]
    statuses = BarangayDisasterStatus.query.filter(
        BarangayDisasterStatus.event_id == event.event_id,
        BarangayDisasterStatus.barangay_id.in_(barangay_ids),
    ).all()
    affected_barangays = len([s for s in statuses if s.status != "normal"])
    affected_families = sum(s.affected_families for s in statuses)

    summary = _relief_summary(barangay_ids, event.event_id)
    requests_submitted = AllocationRecord.query.filter(
        AllocationRecord.event_id == event.event_id,
        AllocationRecord.barangay_id.in_(barangay_ids),
    ).count()
    delivered_count = DistributionRecord.query.join(AllocationRecord).filter(
        AllocationRecord.event_id == event.event_id,
        DistributionRecord.dispatch_status == "delivered",
        AllocationRecord.barangay_id.in_(barangay_ids),
    ).count()
    warehouses_involved = db.session.query(AllocationRecord.fulfilling_office_id).filter(
        AllocationRecord.event_id == event.event_id,
        AllocationRecord.fulfilling_office_id.isnot(None),
        AllocationRecord.barangay_id.in_(barangay_ids),
    ).distinct().count()

    rows = [
        ["Event Name", event.event_name],
        ["Type", event.event_type.title()],
        ["Status", event.status.title()],
        ["Start Date", _fmt_date(event.start_date)],
        ["End Date", _fmt_date(event.end_date) if event.end_date else "Ongoing"],
        ["Barangays Affected", str(affected_barangays)],
        ["Affected Families", f"{affected_families:,}"],
        ["Requests Submitted", str(requests_submitted)],
        ["Packs Requested", f"{summary['requested']:,}"],
        ["Packs Approved", f"{summary['approved']:,}"],
        ["Packs Released / Delivered", f"{summary['released']:,}"],
        ["Completed Deliveries", str(delivered_count)],
        ["Warehouses Involved", str(warehouses_involved)],
    ]
    return {"columns": ["Metric", "Value"], "rows": rows}


# Status of a municipality's stock against what it should hold (forecast stockpile + reserve):
# Sufficient at 100% or more, Low from 50%, Critical below 50% (same tiers as Predictive Analytics).
def _cover_status(stock, target):
    pct = round(stock / target * 100) if target else None
    if pct is None or pct >= 100:
        return pct, "Sufficient"
    return pct, "Low" if pct >= 50 else "Critical"


# Collects the data for the Predictive Analytics report: per municipality, the same typhoon forecast the
# CSWDO/MSWDO Predictive Analytics page uses (95% CI need, recommended stockpile if the season is bad) plus
# the other-disasters reserve, against the food packs held in its warehouse and barangays.
def _build_analytics(filters):
    from app.ml import predict as ml_predict
    from app.models.barangay_inventory import BarangayInventory

    first_month, months = _forecast_window_from_filters(filters)
    _, warehouses, _ = _load_warehouses()
    rows, missing, window = [], [], None
    totals = {"low": 0, "high": 0, "expected": 0, "rec": 0, "reserve": 0, "wh": 0, "brgy": 0, "short": 0}
    has_ci = True

    for lgu in filters["lgus"]:
        lf = ml_predict.forecast_lgu(lgu, months, start_month=first_month)
        if lf is None:
            missing.append(f"No trained forecast for {lgu} - it is left out of this report.")
            continue
        if window is None and lf["months"]:
            first, last = lf["months"][0], lf["months"][-1]
            window = f"{first['label']} {first['year']} - {last['label']} {last['year']}"

        barangays = Barangay.query.filter_by(city_municipality=lgu).all()
        reserve = sum(b.reserve_packs for b in barangays)
        brgy_stock = int(db.session.query(db.func.sum(BarangayInventory.quantity_available)).filter(
            BarangayInventory.barangay_id.in_([b.barangay_id for b in barangays] or [0]),
            BarangayInventory.item_type == "food_pack",
        ).scalar() or 0)
        wh_stock = sum(w["food_pack_qty"] for w in warehouses
                       if w["office"].office_type == "cswdo" and w["office"].area_covered == lgu)

        recommended = lf["horizon_p90"]
        # What the municipality should hold = bad-season stockpile + other-disasters reserve.
        target = recommended + reserve
        held = wh_stock + brgy_stock
        shortfall = max(target - held, 0)
        pct, status = _cover_status(held, target)

        if lf["horizon_ci_low"] is None or lf["horizon_ci_high"] is None:
            has_ci = False
            need_txt = f"{lf['horizon_total']:,}"
        else:
            need_txt = f"{lf['horizon_ci_low']:,} - {lf['horizon_ci_high']:,}"
            totals["low"] += lf["horizon_ci_low"]
            totals["high"] += lf["horizon_ci_high"]
        totals["expected"] += lf["horizon_total"]
        totals["rec"] += recommended
        totals["reserve"] += reserve
        totals["wh"] += wh_stock
        totals["brgy"] += brgy_stock
        totals["short"] += shortfall

        rows.append([
            len(rows) + 1, lgu, need_txt, f"{recommended:,}", f"{reserve:,}",
            f"{wh_stock:,}", f"{brgy_stock:,}", f"{shortfall:,}",
            f"{pct}%" if pct is not None else "-", status,
        ])

    columns = [
        "#", "Municipality", f"Projected Need, 95% CI ({months} mo)", "Recommended if Bad Season",
        "Other Disasters Reserve", "Warehouse Stock", "Barangay Stock", "Shortfall", "Coverage", "Status",
    ]
    if not rows:
        return {"columns": columns, "rows": [], "notes": missing or None, "window": window,
                "record_count": 0, "months": months}

    record_count = len(rows)
    if record_count > 1:
        total_pct, total_status = _cover_status(totals["wh"] + totals["brgy"], totals["rec"] + totals["reserve"])
        rows.append([
            "", "TOTAL",
            f"{totals['low']:,} - {totals['high']:,}" if has_ci else f"{totals['expected']:,}",
            f"{totals['rec']:,}", f"{totals['reserve']:,}", f"{totals['wh']:,}", f"{totals['brgy']:,}",
            f"{totals['short']:,}", f"{total_pct}%" if total_pct is not None else "-", total_status,
        ])

    notes = [
        f"Forecast window: {window} ({months} months)." if window else f"Forecast window: next {months} months.",
        "Same typhoon forecast as the Predictive Analytics page. Projected Need is the 95% confidence interval "
        "of the expected food pack need over the window." if has_ci else
        "Same typhoon forecast as the Predictive Analytics page. Projected Need is the expected food pack need "
        "over the window.",
        "Recommended if Bad Season is the stockpile to hold in case the typhoon season is worse than usual; "
        "Other Disasters Reserve is kept all year for fire, earthquake, etc.",
        "Shortfall = Recommended if Bad Season + Other Disasters Reserve - (Warehouse Stock + Barangay Stock). "
        "Coverage is the stock held as a % of that target (Sufficient 100%+, Low 50-99%, Critical below 50%).",
    ]
    notes += [f"{rec['title']} - {rec['detail']}" for rec in _stock_recommendations(warehouses)]
    return {"columns": columns, "rows": rows, "notes": notes + missing, "window": window,
            "record_count": record_count, "months": months}


# The forecast months for the forecast reports (Stockpile Allocation, Predictive Analytics) from the Start/End Date filter.
# The forecast is monthly, so the dates are widened to whole months; it starts no earlier than this month
# and runs at most 24 months. With no dates: the next 12 months. Also fills the date pickers with the window.
STOCKPILE_MAX_MONTHS = 24


def _forecast_window_from_filters(filters):
    from app.ml.predict import _add_months
    today = ph_today()
    this_month = date(today.year, today.month, 1)
    start = filters["start_date"] if filters["start_date"] != date.min else None
    end = filters["end_date"] - timedelta(days=1) if filters.get("end_date") else None

    first = date(start.year, start.month, 1) if start else _add_months(this_month, 1)
    first = max(first, this_month)
    last = date(end.year, end.month, 1) if end else _add_months(first, STOCKPILE_HORIZON_MONTHS - 1)
    months = (last.year - first.year) * 12 + (last.month - first.month) + 1
    months = min(max(months, 1), STOCKPILE_MAX_MONTHS)
    last_day = _add_months(first, months) - timedelta(days=1)

    filters["date_from"], filters["date_to"] = first.isoformat(), last_day.isoformat()
    return first, months


# Collects the data for the Stockpile Allocation report: per barangay, its current food pack stock,
# the projected need over the chosen months (95% CI), the recommended stockpile if the season is bad, the packs the CSWDO
# still has to give to reach that stockpile, and the year-round 'other disasters' reserve.
def _build_stockpile_allocation(filters):
    from app.ml import predict as ml_predict
    from app.models.barangay_inventory import BarangayInventory

    first_month, months = _forecast_window_from_filters(filters)
    multi_lgu = len(filters["lgus"]) > 1
    rows, missing, window = [], [], None
    totals = {"stock": 0, "low": 0, "high": 0, "expected": 0, "rec": 0, "give": 0, "reserve": 0}
    has_ci = True

    for lgu in filters["lgus"]:
        lgu_forecast = ml_predict.forecast_lgu(lgu, months, start_month=first_month)
        if lgu_forecast is None:
            missing.append(f"No trained forecast for {lgu} - it is left out of this report.")
            continue
        if window is None and lgu_forecast["months"]:
            first, last = lgu_forecast["months"][0], lgu_forecast["months"][-1]
            window = f"{first['label']} {first['year']} - {last['label']} {last['year']}"

        by_id = {b.barangay_id: b for b in Barangay.query.filter_by(city_municipality=lgu).all()}
        on_hand = dict(BarangayInventory.query.with_entities(
            BarangayInventory.barangay_id, BarangayInventory.quantity_available
        ).filter(
            BarangayInventory.barangay_id.in_(list(by_id)),
            BarangayInventory.item_type == "food_pack",
        ).all())

        # Same order as the Barangay Breakdown on Predictive Analytics: largest share of the forecast first.
        for share in sorted(ml_predict.share_breakdown(lgu), key=lambda r: r["share"], reverse=True):
            b = by_id[share["barangay_id"]]
            fb = ml_predict.forecast_barangay(b, months, start_month=first_month)
            stock = on_hand.get(b.barangay_id)
            expected = fb["horizon_total"] if fb else 0
            low = fb["horizon_ci_low"] if fb else None
            high = fb["horizon_ci_high"] if fb else None
            recommended = fb["horizon_p90"] if fb else 0
            to_give = max(recommended - (stock or 0), 0)
            reserve = b.reserve_packs

            if low is None or high is None:
                has_ci = False
                need_txt = f"{expected:,}"
            else:
                need_txt = f"{low:,} - {high:,}"
                totals["low"] += low
                totals["high"] += high
            totals["stock"] += stock or 0
            totals["expected"] += expected
            totals["rec"] += recommended
            totals["give"] += to_give
            totals["reserve"] += reserve

            rows.append([len(rows) + 1] + ([lgu] if multi_lgu else []) + [
                b.barangay_name,
                f"{stock:,}" if stock is not None else "No record",
                need_txt,
                f"{recommended:,}",
                f"{to_give:,}",
                f"{reserve:,}",
            ])

    columns = ["#"] + (["Municipality"] if multi_lgu else []) + [
        "Barangay", "Current Stock", f"Projected Need, 95% CI ({months} mo)",
        "Recommended if Bad Season", "Packs to Give", "Other Disasters Reserve",
    ]
    if not rows:
        return {"columns": columns, "rows": [], "notes": missing or None, "window": window, "record_count": 0,
                "months": months}

    record_count = len(rows)
    total_need = f"{totals['low']:,} - {totals['high']:,}" if has_ci else f"{totals['expected']:,}"
    rows.append(["", "TOTAL"] + ([""] if multi_lgu else []) + [
        f"{totals['stock']:,}", total_need, f"{totals['rec']:,}",
        f"{totals['give']:,}", f"{totals['reserve']:,}",
    ])
    notes = [
        f"Forecast window: {window} ({months} months)." if window else f"Forecast window: next {months} months.",
        "Projected Need is the 95% confidence interval of the expected typhoon food pack need over the window."
        if has_ci else "Projected Need is the expected typhoon food pack need over the window.",
        "Recommended if Bad Season is the stockpile to hold in case the typhoon season is worse than usual.",
        "Packs to Give = Recommended if Bad Season minus the barangay's current stock (0 when it already has enough).",
        "Other Disasters Reserve is kept on hand all year for disasters the typhoon model cannot predict "
        "(fire, earthquake, etc.) and is on top of Packs to Give.",
        f"Total packs to prepare (Packs to Give + Other Disasters Reserve): {totals['give'] + totals['reserve']:,}.",
    ] + missing
    return {"columns": columns, "rows": rows, "notes": notes, "window": window, "record_count": record_count,
            "months": months}


BUILDERS = {
    "relief_requests": _build_relief_requests,
    "distribution": _build_distribution,
    "warehouse_inventory": _build_warehouse_inventory,
    "stock_movement": _build_stock_movement,
    "municipality_summary": _build_municipality_summary,
    "typhoon_summary": _build_typhoon_summary,
    "analytics": _build_analytics,
    "stockpile_allocation": _build_stockpile_allocation,
}

PSWDO_REPORT_TYPES = ("warehouse_inventory", "stock_movement", "analytics")


# Builds any PSWDO/CSWDO report by its type:
# title, letterhead, table columns and rows, and notes.
def build_report(report_type, filters, user=None):
    if report_type not in REPORT_TYPES:
        return None
    info = REPORT_TYPES[report_type]
    data = BUILDERS[report_type](filters)
    used = REPORT_FILTERS[report_type]
    event = filters["event"]
    event_label = "Typhoon Event"
    event_name = event.event_name if event else "All Events"
    if report_type in ("stockpile_allocation", "analytics"):
        months = data.get("months") or STOCKPILE_HORIZON_MONTHS
        coverage = (f"{data['window']} ({months} month{'s' if months != 1 else ''})" if data.get("window")
                    else f"{months} months")
    elif "date" in used:
        coverage = filters["period_label"]
    elif "event" in used and event:
        # Event-based reports cover the event's own dates.
        coverage = f"{_fmt_date(event.start_date)} - {_fmt_date(event.end_date) if event.end_date else 'Ongoing'}"
    elif "event" in used:
        coverage = "All Time"
    else:
        coverage = "Current Snapshot"
    # Reports without an Event filter say what they are based on instead.
    if report_type in ("stockpile_allocation", "analytics"):
        event_label, event_name = "Basis", "Typhoon forecast + other disasters reserve"
    elif report_type == "warehouse_inventory":
        event_label, event_name = "Basis", "Current warehouse stock"
    elif report_type == "stock_movement":
        event_label, event_name = "Movements", "All warehouse stock movements"

    return {
        "report_type": report_type,
        "filters_used": used,
        "title": info["title"],
        "description": info["description"],
        "columns": data["columns"],
        "rows": data["rows"],
        "record_count": data.get("record_count", len(data["rows"])),
        "notes": data.get("notes"),
        "coverage": coverage,
        "event_label": event_label,
        "event_name": event_name,
        "municipality_label": filters["municipality"] if filters["municipality"] != "all" else "All Municipalities",
        "date_generated": ph_now(),
        "prepared_by": user.name if user else "PSWDO Officer",
        "prepared_by_role": ROLE_LABELS.get(user.role, user.role) if user else "PSWDO Officer",
        "letterhead": build_letterhead(user),
    }


BARANGAY_REPORT_TYPES = {
    "damage_reports": {
        "title": "Barangay Report History",
        "description": "All barangay reports this barangay has submitted, with review status.",
        "icon": "clipboard",
    },
    "relief_deliveries": {
        "title": "Relief Delivery Report",
        "description": "Complete history of food pack deliveries received by this barangay.",
        "icon": "truck",
    },
    "stock_movements": {
        "title": "Stock Movement History",
        "description": "Every food pack movement in this barangay's inventory - received, distributed, adjusted, expired.",
        "icon": "package",
    },
}

BARANGAY_STOCK_SOURCE_LABELS = {
    "delivery": "Received",
    "distribution": "Distributed",
    "adjustment": "Adjustment",
    "damaged_return": "Damaged - Returned to Warehouse",
    "expired": "Expired Food Packs",
}

BARANGAY_REPORT_STATUS_LABELS = {
    "draft": "Draft",
    "pending": "Submitted",
    "returned": "Returned",
    "verified": "Verified",
    "approved": "Approved",
    "declined": "Declined",
    "fulfilled": "Fulfilled",
}


# Reads the barangay report filters (event and start/end date).
def resolve_barangay_filters(args):
    event_id = args.get("event_id", type=int)
    event = DisasterEvent.query.get(event_id) if event_id else None
    period = _resolve_period(args)

    return {
        "event": event,
        "event_id": event.event_id if event else None,
        **period,
        "query": {"event_id": event.event_id if event else "", **period["query"]},
    }


# Collects the data for the barangay's Reports report (its situation reports).
def _build_barangay_damage_reports(barangay, filters):
    q = BarangayReport.query.filter(
        BarangayReport.barangay_id == barangay.barangay_id,
        BarangayReport.status != "draft",
        BarangayReport.created_at >= filters["start_date"],
    )
    q = _before_end(q, BarangayReport.created_at, filters)
    if filters["event_id"]:
        q = q.filter(BarangayReport.event_id == filters["event_id"])
    records = q.order_by(BarangayReport.created_at.desc()).all()

    rows = []
    for i, r in enumerate(records, start=1):
        rows.append([
            i, r.ref, r.event.event_name if r.event else "-", _fmt_date(r.submitted_at),
            f"{r.affected_families:,}", f"{r.affected_individuals:,}",
            BARANGAY_REPORT_STATUS_LABELS.get(r.status, r.status.title()),
        ])
    return {
        "columns": ["#", "Report ID", "Typhoon Event", "Date Submitted", "Affected Families", "Affected Individuals", "Status"],
        "rows": rows,
    }


# Collects the data for the barangay's Relief Deliveries report (deliveries received).
def _build_barangay_relief_deliveries(barangay, filters):
    q = DistributionRecord.query.filter(
        DistributionRecord.barangay_id == barangay.barangay_id,
        DistributionRecord.distribution_date >= filters["start_date"],
    )
    q = _before_end(q, DistributionRecord.distribution_date, filters)
    if filters["event_id"]:
        q = q.join(AllocationRecord, DistributionRecord.allocation_id == AllocationRecord.allocation_id).filter(
            AllocationRecord.event_id == filters["event_id"]
        )
    records = q.order_by(DistributionRecord.distribution_date.desc()).all()

    rows = []
    for i, d in enumerate(records, start=1):
        fulfilling = d.allocation.fulfilling_office or d.allocation.office
        rows.append([
            i, f"D-{d.distribution_date.year}-{d.distribution_id:03d}",
            fulfilling.office_name if fulfilling else "-", f"{d.quantity_released:,}",
            _fmt_date(d.distribution_date), DISPATCH_STATUS_LABELS.get(d.dispatch_status, d.dispatch_status),
            d.received_by or "-",
        ])
    return {
        "columns": ["#", "Distribution ID", "Warehouse", "Food Packs", "Date", "Status", "Received By"],
        "rows": rows,
    }


# Collects the data for the barangay's Stock Movements report.
def _build_barangay_stock_movements(barangay, filters):
    from app.models.barangay_inventory import BarangayStockLog

    q = BarangayStockLog.query.filter(
        BarangayStockLog.barangay_id == barangay.barangay_id,
        BarangayStockLog.created_at >= filters["start_date"],
    )
    q = _before_end(q, BarangayStockLog.created_at, filters)
    event = filters["event"]
    if event:
        q = q.filter(db.func.date(BarangayStockLog.created_at) >= event.start_date)
        if event.end_date:
            q = q.filter(db.func.date(BarangayStockLog.created_at) <= event.end_date)
    logs = q.order_by(BarangayStockLog.created_at.desc(), BarangayStockLog.log_id.desc()).all()
    return _barangay_stock_movement_table(logs)


# Builds the rows of the barangay stock movement table.
def _barangay_stock_movement_table(logs):
    rows = []
    for i, l in enumerate(logs, start=1):
        label = (stock_log_label(l.item_type, l.delta, l.source_type, l.reason)
                 or BARANGAY_STOCK_SOURCE_LABELS.get(l.source_type, l.source_type.title()))
        details = l.reason or "-"
        if l.family and l.family.family_name not in details:
            details = f"{details} · {l.family.family_name}" if l.reason else l.family.family_name
        rows.append([
            i, l.created_at.strftime("%b %d, %Y %I:%M %p") if l.created_at else "-",
            label, l.item_name, f"{l.delta:+,}", details,
            f"{len(l.proof_photo_list)} photo{'s' if len(l.proof_photo_list) != 1 else ''}" if l.proof_photo_list else "-",
            l.updated_by_user.name if l.updated_by_user else "-",
        ])

    return {
        "columns": ["#", "Date", "Movement", "Item", "Quantity", "Details", "Photo Proof", "Recorded By"],
        "rows": rows,
    }


BARANGAY_BUILDERS = {
    "damage_reports": _build_barangay_damage_reports,
    "relief_deliveries": _build_barangay_relief_deliveries,
    "stock_movements": _build_barangay_stock_movements,
}


# Builds any barangay report by its type:
# title, letterhead, table columns and rows, and notes.
def build_barangay_report(report_type, barangay, filters, user=None):
    if report_type not in BARANGAY_REPORT_TYPES:
        return None
    info = BARANGAY_REPORT_TYPES[report_type]
    data = BARANGAY_BUILDERS[report_type](barangay, filters)
    coverage = filters["period_label"]

    return {
        "report_type": report_type,
        "filters_used": BARANGAY_REPORT_FILTERS[report_type],
        "title": info["title"],
        "description": info["description"],
        "columns": data["columns"],
        "rows": data["rows"],
        "record_count": len(data["rows"]),
        "notes": data.get("notes"),
        "coverage": coverage,
        "event_name": filters["event"].event_name if filters["event"] else "All Events",
        "municipality_label": f"Brgy. {barangay.barangay_name}, {barangay.city_municipality}",
        "date_generated": ph_now(),
        "prepared_by": user.name if user else "Barangay User",
        "prepared_by_role": ROLE_LABELS.get(user.role, user.role) if user else "Barangay User",
        "letterhead": build_letterhead(user, barangay=barangay),
    }


# Builds the barangay stock movement Excel export (with the filters used).
def build_barangay_movement_export(barangay, logs, type_label, date_from, date_to, user=None):
    info = BARANGAY_REPORT_TYPES["stock_movements"]
    data = _barangay_stock_movement_table(logs)
    if date_from or date_to:
        coverage = f"{_fmt_date(date_from) if date_from else 'Start'} to {_fmt_date(date_to) if date_to else 'Present'}"
    else:
        coverage = "All Time"
    return {
        "report_type": "stock_movements",
        "title": info["title"],
        "description": info["description"],
        "columns": data["columns"],
        "rows": data["rows"],
        "record_count": len(data["rows"]),
        "notes": data.get("notes"),
        "coverage": coverage,
        "event_label": "Movement Type",
        "event_name": type_label,
        "municipality_label": f"Brgy. {barangay.barangay_name}, {barangay.city_municipality}",
        "date_generated": ph_now(),
        "prepared_by": user.name if user else "Barangay User",
        "prepared_by_role": ROLE_LABELS.get(user.role, user.role) if user else "Barangay User",
        "letterhead": build_letterhead(user, barangay=barangay),
    }
