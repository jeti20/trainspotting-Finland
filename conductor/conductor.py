"""Conductor - turns Finnish trains into OpenTelemetry traces.

A train run is a trace, a station is a service, a delay is a span:

    VR  "IC 27 Helsinki -> Oulu"            root = the timetable: departure -> PLANNED arrival
    |- Helsinki  ride     CLIENT            departure -> arrival at the next timing point
    |  '- Pasila   stop   SERVER            arrival -> departure (dwell), ERROR when late
    |     '- Pasila  late INTERNAL          scheduled arrival -> actual arrival
    |- Pasila    ride     CLIENT
    ...

The root span is sent when the train departs and ends at the planned arrival,
so in the waterfall a late train's spans stick out past its timetable.
Every CLIENT/SERVER pair is one edge of Tempo's service graph, so the graph
redraws the rail network. Spans of one train arrive over hours; trace and span
IDs are derived from the train and the stop, so they all land in one trace.

Standard library only. Data: https://www.digitraffic.fi/en/railway-traffic/ (CC BY 4.0).
"""

import collections
import copy
import gzip
import hashlib
import json
import logging
import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

API = os.environ.get("DIGITRAFFIC_API", "https://rata.digitraffic.fi/api/v1")
USER = os.environ.get("DIGITRAFFIC_USER", "trainspotting-portfolio")
OTLP = os.environ.get("OTLP_ENDPOINT", "http://alloy:4318")
POLL = int(os.environ.get("POLL_SECONDS", "30"))
CATEGORIES = set(os.environ.get("TRAIN_CATEGORIES", "Long-distance,Commuter").split(","))
STATE_FILE = os.environ.get("STATE_FILE", "/data/state.json")
MAX_SPANS_PER_REQUEST = 2000
ANNOUNCE_WINDOW_S = 15 * 60
# How often the full live-train list is re-read to correct "running" (trains that
# finished while the conductor was down never send it a final update).
REFRESH_SECONDS = int(os.environ.get("REFRESH_SECONDS", "900"))
# GPS fixes older than this are not shown as "where the train is now".
LOCATION_MAX_AGE_S = 300
METRICS_PORT = int(os.environ.get("METRICS_PORT", "9464"))

# A stop counts as late (span status ERROR) from this many minutes - the
# thresholds Finnish punctuality statistics use.
LATE_MINUTES = {"Commuter": 3, "Long-distance": 5}
DEFAULT_LATE_MINUTES = 5

# Top-level delay cause categories; Digitraffic only publishes Finnish names.
CAUSES_EN = {
    "A": "Timetable and operations",
    "E": "Running ahead of schedule",
    "H": "Staff",
    "I": "Other causes",
    "J": "Train formation",
    "K": "Rolling stock (multiple units, coaches)",
    "L": "Traffic control",
    "M": "Passenger service",
    "O": "Accident",
    "P": "Traffic control systems",
    "R": "Track work",
    "S": "Overhead line",
    "T": "Track",
    "V": "Locomotives",
    "X": "Reported to traffic centre",
}

KIND_INTERNAL, KIND_SERVER, KIND_CLIENT = 1, 2, 3
STATUS_OK, STATUS_ERROR = 1, 2
OPERATOR_SERVICE = "VR"

log = logging.getLogger("conductor")


# --------------------------------------------------------------------------- helpers

def ns(ts):
    """ISO-8601 'Z' timestamp -> unix nanoseconds."""
    return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()) * 10**9


def hex_id(*parts, length=16):
    return hashlib.sha256("/".join(map(str, parts)).encode()).hexdigest()[: length * 2]


def attrs(**kv):
    out = []
    for key, value in kv.items():
        if value is None or value == "":
            continue
        key = key.replace("__", ".")
        if isinstance(value, bool):
            v = {"boolValue": value}
        elif isinstance(value, int):
            v = {"intValue": str(value)}
        elif isinstance(value, float):
            v = {"doubleValue": value}
        else:
            v = {"stringValue": str(value)}
        out.append({"key": key, "value": v})
    return out


# --------------------------------------------------------------------------- labels
# Every span carries a `label` attribute: one plain sentence. Grafana's trace view
# shows it next to the span bar (Tempo datasource: spanBar = Tag "label"), so a
# trace reads like a trip report instead of "ride 31m 8s".

FINLAND = ZoneInfo("Europe/Helsinki")


def clock(ns_value):
    """Unix nanoseconds -> local Finnish time rounded to the minute, '18:31'
    (rounded like Digitraffic's differenceInMinutes, so the two agree)."""
    return datetime.fromtimestamp(round(ns_value / 6e10) * 60, FINLAND).strftime("%H:%M")


def duration_text(seconds):
    seconds = max(0, round(seconds))
    if seconds < 60:
        return f"{seconds} s"
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60:02d} min"


def delay_text(minutes):
    if minutes > 0:
        return f"{minutes} min late"
    if minutes < 0:
        return f"{-minutes} min early"
    return "on time"


def ride_label(name_from, name_to, seconds, gained):
    change = f", lost {gained} min" if gained > 0 else f", made up {-gained} min" if gained < 0 else ""
    return f"{name_from} → {name_to}, {duration_text(seconds)}{change}"


def stop_label(stopping, name, seconds, delay, track=None):
    if not stopping:
        return f"Passed {name}, {delay_text(delay)}"
    where = f" (track {track})" if track else ""
    return f"Stopped {duration_text(seconds)} at {name}{where}, {delay_text(delay)}"


def station_name(stations, code):
    return stations.get(code, {}).get("name", code)


def train_label(train):
    line = train.get("commuterLineID")
    if line:
        return f"{line} {train['trainNumber']}"
    return f"{train['trainType']} {train['trainNumber']}"


# --------------------------------------------------------------------------- model

def group_stops(rows, keep_cancelled=False):
    """Timetable rows (ARRIVAL/DEPARTURE pairs) -> list of stops {code, arr, dep}."""
    stops = []
    for row in rows:
        if row.get("cancelled") and not keep_cancelled:
            continue
        code = row["stationShortCode"]
        if row["type"] == "DEPARTURE" and stops and stops[-1]["code"] == code and stops[-1]["dep"] is None:
            stops[-1]["dep"] = row
        else:
            stops.append({"code": code, "arr": None, "dep": None, row["type"].lower()[:3]: row})
    return stops


def late_threshold(train):
    return LATE_MINUTES.get(train["trainCategory"], DEFAULT_LATE_MINUTES)


def train_attrs(train, stations, stops):
    first, last = stops[0]["code"], stops[-1]["code"]
    key = f"{train['departureDate']}/{train['trainNumber']}"
    return dict(
        train__name=train_label(train),
        train__number=train["trainNumber"],
        train__type=train["trainType"],
        train__category=train["trainCategory"],
        train__commuter_line=train.get("commuterLineID"),
        train__departure_date=train["departureDate"],
        train__route=f"{station_name(stations, first)} → {station_name(stations, last)}",
        # "IC 27 Helsinki → Oulu, 27 Oct|<trace id>" - the dashboard's train picker
        # lists these and splits them into a readable name and the trace ID.
        train__pick=f"{train_label(train)} {station_name(stations, first)} → {station_name(stations, last)}, "
                    f"{date.fromisoformat(train['departureDate']):%d %b}|{hex_id(key)}",
    )


def cause_events(row, ts_ns, cause_names):
    events = []
    for cause in row.get("causes") or []:
        code = cause.get("categoryCode", "")
        detail = cause.get("detailedCategoryCode", "")
        events.append({
            "timeUnixNano": str(ts_ns),
            "name": "delay cause",
            "attributes": attrs(
                cause__code=detail or code,
                cause__category=CAUSES_EN.get(code, code),
                cause__detail=cause_names.get(detail),
            ),
        })
    return events


class Batch:
    """Spans grouped by station (= OTLP resource) plus log records."""

    def __init__(self, stations, announce_after_ns=0):
        self.stations = stations
        self.announce_after_ns = announce_after_ns  # older arrivals get spans, not announcements
        self.spans = {}
        self.logs = []

    def __len__(self):
        return sum(len(s) for s in self.spans.values())

    def span(self, service_code, span):
        self.spans.setdefault(service_code, []).append(span)

    def resource(self, code):
        if code == OPERATOR_SERVICE:
            return attrs(service__name=OPERATOR_SERVICE)
        st = self.stations.get(code, {})
        return attrs(
            service__name=station_name(self.stations, code),
            station__code=code,
            station__lat=st.get("lat"),
            station__lon=st.get("lon"),
        )

    def traces_payload(self):
        return {"resourceSpans": [
            {"resource": {"attributes": self.resource(code)},
             "scopeSpans": [{"scope": {"name": "trainspotting.conductor"}, "spans": spans}]}
            for code, spans in self.spans.items()
        ]}

    def logs_payload(self):
        return {"resourceLogs": [{
            "resource": {"attributes": attrs(service__name="station-announcements")},
            "scopeLogs": [{"scope": {"name": "trainspotting.conductor"}, "logRecords": self.logs}],
        }]}


def process_train(train, state, stations, cause_names, batch):
    """Add spans for every stop of `train` that completed since the last call.

    `state` is this train's entry in the persisted state:
    {"done": [stop indexes], "root": bool, "cancelled": bool}.
    """
    cancelled = bool(train.get("cancelled"))
    # A cancelled train has every row cancelled; keep them to name the route.
    stops = group_stops(train.get("timeTableRows", []), keep_cancelled=cancelled)
    if len(stops) < 2:
        return
    key = f"{train['departureDate']}/{train['trainNumber']}"
    trace_id = hex_id(key)
    root_id = hex_id(key, "root", length=8)
    base = train_attrs(train, stations, stops)
    threshold = late_threshold(train)

    first_dep = stops[0]["dep"] or {}
    if not state.get("root") and (cancelled or "actualTime" in first_dep):
        emit_root(batch, trace_id, root_id, base, stops, cancelled)
        state["root"] = True
        state["cancelled"] = cancelled
    if cancelled:
        if not state.get("cancelled"):  # cancelled on the way
            emit_cancelled(batch, trace_id, root_id, key, base, stations, stops)
            state["cancelled"] = True
        return

    done = set(state.setdefault("done", []))
    last_dep = None  # (stop index, departure row) of the latest stop the train left
    for i, stop in enumerate(stops):
        arr, dep = stop["arr"], stop["dep"]
        final = i == len(stops) - 1
        arrived = arr and "actualTime" in arr
        left = final or (dep and "actualTime" in dep)
        if i > 0 and i not in done and last_dep and arrived and left:
            emit_segment(batch, trace_id, root_id, key, base, threshold, stations, cause_names,
                         stops, last_dep, i)
            done.add(i)
        if dep and "actualTime" in dep:
            last_dep = (i, dep)
    state["done"] = sorted(done)


def emit_segment(batch, trace_id, root_id, key, base, threshold, stations, cause_names, stops, last_dep, i):
    j, dep_row = last_dep
    stop = stops[i]
    arr, dep = stop["arr"], stop["dep"]
    code_from, code_to = stops[j]["code"], stop["code"]
    arr_ns = ns(arr["actualTime"])
    dep_ns = ns(dep["actualTime"]) if dep and "actualTime" in dep else arr_ns
    delay = arr.get("differenceInMinutes", 0)
    stopping = arr.get("trainStopping", False) and arr.get("commercialStop", False)
    late = delay >= threshold
    ride_id = hex_id(key, i, "ride", length=8)
    stop_id = hex_id(key, i, "stop", length=8)
    name_from, name_to = station_name(stations, code_from), station_name(stations, code_to)
    left_ns = ns(dep_row["actualTime"])
    gained = delay - dep_row.get("differenceInMinutes", 0)

    batch.span(code_from, {
        "traceId": trace_id, "spanId": ride_id, "parentSpanId": root_id,
        "name": "ride", "kind": KIND_CLIENT,
        "startTimeUnixNano": str(left_ns), "endTimeUnixNano": str(arr_ns),
        "attributes": attrs(**base, label=ride_label(name_from, name_to, (arr_ns - left_ns) / 1e9, gained),
                            rail__from=name_from, rail__to=name_to,
                            rail__segment=f"{name_from} → {name_to}",
                            delay__at_departure_minutes=dep_row.get("differenceInMinutes", 0),
                            delay__gained_minutes=gained,
                            # made-up time as a positive number, for "where do trains catch up?"
                            delay__recovered_minutes=max(0, dep_row.get("differenceInMinutes", 0) - delay) or None,
                            peer__service=name_to),
        "status": {"code": STATUS_OK},
    })
    batch.span(code_to, {
        "traceId": trace_id, "spanId": stop_id, "parentSpanId": ride_id,
        "name": "stop" if stopping else "pass", "kind": KIND_SERVER,
        "startTimeUnixNano": str(arr_ns), "endTimeUnixNano": str(dep_ns),
        "attributes": attrs(**base, label=stop_label(stopping, name_to, (dep_ns - arr_ns) / 1e9, delay,
                                                     arr.get("commercialTrack")),
                            delay__minutes=delay, rail__track=arr.get("commercialTrack"),
                            journey__final=i == len(stops) - 1),
        "status": {"code": STATUS_ERROR, "message": f"{delay} min late"} if late else {"code": STATUS_OK},
        "events": cause_events(arr, arr_ns, cause_names),
    })
    sched_ns = ns(arr["scheduledTime"])
    if arr_ns - sched_ns >= 60 * 10**9:
        batch.span(code_to, {
            "traceId": trace_id, "spanId": hex_id(key, i, "late", length=8), "parentSpanId": stop_id,
            "name": "late", "kind": KIND_INTERNAL,
            "startTimeUnixNano": str(sched_ns), "endTimeUnixNano": str(arr_ns),
            "attributes": attrs(**base, delay__minutes=delay,
                                label=f"Due {clock(sched_ns)}, arrived {clock(arr_ns)}: {delay_text(delay)}"),
            "status": {"code": STATUS_ERROR if late else STATUS_OK},
        })
    if stopping and arr_ns >= batch.announce_after_ns:
        when = "on time" if delay <= 0 else f"{delay} min late"
        track = f", track {arr['commercialTrack']}" if arr.get("commercialTrack") else ""
        batch.logs.append({
            "timeUnixNano": str(arr_ns),
            "severityNumber": 13 if late else 9,
            "severityText": "WARN" if late else "INFO",
            "body": {"stringValue": f"{base['train__name']} {base['train__route']} arrived at {name_to} {when}{track}"},
            "attributes": attrs(station=name_to, train=base["train__name"], delay_minutes=delay,
                                train_category=base["train__category"]),
            "traceId": trace_id, "spanId": stop_id,
        })


def emit_root(batch, trace_id, root_id, base, stops, cancelled):
    """The timetable: from departure to the planned arrival at the last station."""
    first_dep = stops[0]["dep"] or stops[0]["arr"]
    last_arr = stops[-1]["arr"] or stops[-1]["dep"]
    start = ns(first_dep.get("actualTime") or first_dep["scheduledTime"])
    planned_end = ns(last_arr["scheduledTime"])
    batch.span(OPERATOR_SERVICE, {
        "traceId": trace_id, "spanId": root_id,
        "name": f"{base['train__name']} {base['train__route']}", "kind": KIND_INTERNAL,
        "startTimeUnixNano": str(start), "endTimeUnixNano": str(max(planned_end, start)),
        "attributes": attrs(**base, label=f"Timetable: leaves {clock(start)}, "
                                          f"due at {clock(planned_end)}" + (" - CANCELLED" if cancelled else ""),
                            train__planned_arrival=last_arr["scheduledTime"],
                            train__timing_points=len(stops), train__cancelled=cancelled),
        "status": {"code": STATUS_ERROR, "message": "cancelled"} if cancelled else {"code": STATUS_OK},
    })
    if cancelled:
        announce_cancelled(batch, trace_id, root_id, base)


def emit_cancelled(batch, trace_id, root_id, key, base, stations, stops):
    now = time.time_ns()
    span_id = hex_id(key, "cancelled", length=8)
    batch.span(OPERATOR_SERVICE, {
        "traceId": trace_id, "spanId": span_id, "parentSpanId": root_id,
        "name": "cancelled", "kind": KIND_INTERNAL,
        "startTimeUnixNano": str(now), "endTimeUnixNano": str(now),
        "attributes": attrs(**base, label=f"Cancelled on the way, at {clock(now)}"),
        "status": {"code": STATUS_ERROR, "message": "cancelled"},
    })
    announce_cancelled(batch, trace_id, span_id, base)


def announce_cancelled(batch, trace_id, span_id, base):
    batch.logs.append({
        "timeUnixNano": str(time.time_ns()),
        "severityNumber": 17, "severityText": "ERROR",
        "body": {"stringValue": f"{base['train__name']} {base['train__route']} is cancelled"},
        "attributes": attrs(train=base["train__name"], train_category=base["train__category"]),
        "traceId": trace_id, "spanId": span_id,
    })


# --------------------------------------------------------------------------- I/O

def get_json(path):
    req = urllib.request.Request(f"{API}{path}", headers={
        "Digitraffic-User": USER, "Accept-Encoding": "gzip", "User-Agent": USER})
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
    return json.loads(body)


def post_otlp(path, payload):
    req = urllib.request.Request(f"{OTLP}{path}", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()


def load_metadata():
    stations = {
        s["stationShortCode"]: {
            "name": s["stationName"].removesuffix(" asema"),
            "lat": round(s["latitude"], 4),
            "lon": round(s["longitude"], 4),
            "passenger": s["passengerTraffic"],
            "country": s["countryCode"],
        }
        for s in get_json("/metadata/stations")
    }
    causes = {c["detailedCategoryCode"]: c["detailedCategoryName"]
              for c in get_json("/metadata/detailed-cause-category-codes")}
    return stations, causes


# --------------------------------------------------------------------------- /metrics

class Metrics:
    """The conductor's own Prometheus metrics, plus the station list as an info metric.

    The map draws stations from traces; trainspotting_station_info is the one
    thing it shows that does not come from a train - every station Digitraffic
    knows, so stations without any train stand out.
    """

    def __init__(self, stations):
        self.stations = stations
        self.lock = threading.Lock()
        self.counters = {"polls": 0, "poll_errors": 0, "train_errors": 0, "location_errors": 0, "spans": 0, "announcements": 0}
        self.causes = collections.Counter()   # delay cause category -> recent stops with it
        self.running = collections.Counter()  # train category -> trains on the move now
        self.positions = []                   # trains on the move with a recent GPS fix
        self.last_success = 0.0

    def add(self, **inc):
        with self.lock:
            for key, value in inc.items():
                self.counters[key] += value

    def set_positions(self, positions):
        with self.lock:
            self.positions = list(positions)

    def set_trains(self, running, causes):
        with self.lock:
            self.running = collections.Counter(running)
            self.causes = collections.Counter(causes)

    def render(self):
        def esc(v):
            return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")

        out = ["# HELP trainspotting_station_info Every station and timing point Digitraffic knows (value 1).",
               "# TYPE trainspotting_station_info gauge"]
        for code, st in sorted(self.stations.items()):
            out.append(
                f'trainspotting_station_info{{service="{esc(st["name"])}",station_code="{esc(code)}",'
                f'station_lat="{st["lat"]}",station_lon="{st["lon"]}",'
                f'passenger="{str(st.get("passenger", False)).lower()}",country="{esc(st.get("country", ""))}"}} 1')
        with self.lock:
            counters, last = dict(self.counters), self.last_success
            causes, running, positions = dict(self.causes), dict(self.running), list(self.positions)
        # if fetching locations keeps failing, old positions disappear instead of freezing on the map
        positions = [p for p in positions if time.time() - p["ts"] <= LOCATION_MAX_AGE_S]
        out += ["# HELP trainspotting_trains_running Trains on the move right now (Digitraffic runningCurrently).",
                "# TYPE trainspotting_trains_running gauge"]
        out += [f'trainspotting_trains_running{{train_category="{esc(cat)}"}} {running.get(cat, 0)}'
                for cat in sorted(CATEGORIES)]
        out += ["# HELP trainspotting_delay_causes_recent Stops with an official delay cause, trains of today and yesterday.",
                "# TYPE trainspotting_delay_causes_recent gauge"]
        out += [f'trainspotting_delay_causes_recent{{category="{esc(cat)}"}} {n}' for cat, n in sorted(causes.items())]
        # One series per train; the position is in the value, never in a label, so a
        # moving train does not create a new series on every poll.
        for name, field, help_ in (
                ("latitude", "lat", "Latest GPS latitude of a train on the move."),
                ("longitude", "lon", "Latest GPS longitude of a train on the move."),
                ("speed_kmh", "speed", "Speed at the latest GPS fix, km/h."),
                ("delay_minutes", "delay", "Minutes late at the latest timing point the train passed."),
                ("location_timestamp_seconds", "ts", "Time of the latest GPS fix.")):
            out += [f"# HELP trainspotting_train_{name} {help_}", f"# TYPE trainspotting_train_{name} gauge"]
            out += [f'trainspotting_train_{name}{{train="{esc(p["train"])}",train_category="{esc(p["category"])}",'
                    f'trace_id="{p["trace_id"]}"}} {p[field]}' for p in positions]
        for key, help_ in (("polls", "Digitraffic polls"), ("poll_errors", "Failed polls"),
                           ("train_errors", "Trains skipped because their data could not be processed"),
                           ("location_errors", "Failed GPS location fetches"),
                           ("spans", "Spans sent to Alloy"), ("announcements", "Announcements sent to Alloy")):
            out += [f"# HELP trainspotting_{key}_total {help_}.", f"# TYPE trainspotting_{key}_total counter",
                    f"trainspotting_{key}_total {counters[key]}"]
        out += ["# HELP trainspotting_last_success_timestamp_seconds Last poll that reached Alloy.",
                "# TYPE trainspotting_last_success_timestamp_seconds gauge",
                f"trainspotting_last_success_timestamp_seconds {last}"]
        return "\n".join(out) + "\n"


def serve_metrics(metrics):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/metrics":
                self.send_error(404)
                return
            body = metrics.render().encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # no access log
            pass

    server = ThreadingHTTPServer(("0.0.0.0", METRICS_PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"version": 0, "trains": {}}


def save_state(state):
    keep_from = (date.today() - timedelta(days=2)).isoformat()
    state["trains"] = {k: v for k, v in state["trains"].items() if k.split("/")[0] >= keep_from}
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def send(batch):
    if len(batch):
        post_otlp("/v1/traces", batch.traces_payload())
    if batch.logs:
        post_otlp("/v1/logs", batch.logs_payload())


def poll_once(state, stations, causes, metrics=None):
    """One poll; returns the new state. The old one stays valid if sending fails
    (re-sent spans have the same IDs, and Tempo deduplicates them)."""
    state = copy.deepcopy(state)
    trains = get_json(f"/live-trains?version={state['version']}")
    # Loki refuses lines much older than the newest one in a stream, and an
    # announcement from hours ago is not news anyway.
    announce_after = time.time_ns() - ANNOUNCE_WINDOW_S * 10**9
    batch, spans, logs = Batch(stations, announce_after), 0, 0
    for train in trains:
        state["version"] = max(state["version"], train["version"])
        if train["trainCategory"] not in CATEGORIES:
            continue
        key = f"{train['departureDate']}/{train['trainNumber']}"
        entry = state["trains"].setdefault(key, {})
        try:
            update_train_info(entry, train, stations)
            process_train(train, entry, stations, causes, batch)
        except Exception:  # one odd train must not stop every poll after it
            log.exception("skipping train %s", key)
            if metrics:
                metrics.add(train_errors=1)
        if len(batch) >= MAX_SPANS_PER_REQUEST:
            spans, logs = spans + len(batch), logs + len(batch.logs)
            send(batch)
            batch = Batch(stations, announce_after)
    spans, logs = spans + len(batch), logs + len(batch.logs)
    send(batch)
    log.info("trains changed=%d spans=%d announcements=%d version=%d",
             len(trains), spans, logs, state["version"])
    if metrics:
        metrics.add(spans=spans, announcements=logs)
        publish_train_info(state, metrics)
    return state


def update_train_info(entry, train, stations=None):
    """What the dashboard shows per train: is it running, its name, its delay at the
    latest timing point, and its delay causes so far.

    Traffic control often records a cause after the train has passed, so causes are
    counted from the train's current rows, not from the spans already sent.
    """
    rows = train.get("timeTableRows", [])
    entry["running"] = bool(train.get("runningCurrently"))
    entry["category"] = train["trainCategory"]
    if rows and stations is not None:
        route = f"{station_name(stations, rows[0]['stationShortCode'])} → {station_name(stations, rows[-1]['stationShortCode'])}"
        entry["name"] = f"{train_label(train)} {route}"
    passed = [r for r in rows if "actualTime" in r]
    entry["delay"] = passed[-1].get("differenceInMinutes", 0) if passed else 0
    entry["causes"] = dict(collections.Counter(
        CAUSES_EN.get(c.get("categoryCode", ""), "Unknown")
        for row in train.get("timeTableRows", []) for c in row.get("causes") or []))


def publish_train_info(state, metrics):
    # "today" alone would empty the panel every midnight: count today's and yesterday's trains
    since = (datetime.now(ZoneInfo("Europe/Helsinki")).date() - timedelta(days=1)).isoformat()
    recent = [v for k, v in state["trains"].items() if k.split("/")[0] >= since]
    metrics.set_trains(
        running=[v["category"] for v in state["trains"].values() if v.get("running")],
        causes=sum((collections.Counter(v.get("causes", {})) for v in recent), collections.Counter()))


def refresh_train_info(state, metrics, trains=None, stations=None):
    """Re-read running/causes for every current train (no spans are sent).

    A train that finished while the conductor was down drops out of the API
    without a final update, so every train not in the list stops counting as running.
    """
    trains = get_json("/live-trains?version=0") if trains is None else trains
    for entry in state["trains"].values():
        entry["running"] = False
    for train in trains:
        if train["trainCategory"] in CATEGORIES:
            key = f"{train['departureDate']}/{train['trainNumber']}"
            update_train_info(state["trains"].setdefault(key, {}), train, stations)
    publish_train_info(state, metrics)


def train_positions(state, locations, now_s):
    """GPS fixes (/train-locations/latest) of the trains we follow that are on the move."""
    out = []
    for loc in locations:
        key = f"{loc['departureDate']}/{loc['trainNumber']}"
        entry = state["trains"].get(key)
        if not entry or not entry.get("running") or "name" not in entry:
            continue
        ts = datetime.fromisoformat(loc["timestamp"].replace("Z", "+00:00")).timestamp()
        if now_s - ts > LOCATION_MAX_AGE_S:
            continue
        lon, lat = loc["location"]["coordinates"]
        out.append({"train": entry["name"], "category": entry["category"], "trace_id": hex_id(key),
                    "lat": round(lat, 5), "lon": round(lon, 5), "speed": loc.get("speed", 0),
                    "delay": entry.get("delay", 0), "ts": int(ts)})
    return out


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stations, causes = load_metadata()
    log.info("loaded %d stations, %d delay causes; categories=%s", len(stations), len(causes), sorted(CATEGORIES))
    metrics = Metrics(stations)
    serve_metrics(metrics)
    state = load_state()
    last_refresh = 0.0
    while True:
        if time.time() - last_refresh >= REFRESH_SECONDS:
            try:
                refresh_train_info(state, metrics, stations=stations)
                last_refresh = time.time()
            except Exception:
                log.exception("could not refresh train info, continuing")
        metrics.add(polls=1)
        try:
            state = poll_once(state, stations, causes, metrics)
            save_state(state)
            metrics.last_success = time.time()
        except Exception:  # keep running through API or collector hiccups
            metrics.add(poll_errors=1)
            log.exception("poll failed, retrying in %ds", POLL)
        try:  # where the trains are now: a separate call, so a failure here never stops the traces
            metrics.set_positions(train_positions(state, get_json("/train-locations/latest"), time.time()))
        except Exception:
            metrics.add(location_errors=1)
            log.exception("could not fetch train locations")
        time.sleep(POLL)


if __name__ == "__main__":
    main()
