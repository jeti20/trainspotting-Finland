"""Unit tests on a real train: IC 148 Pieksämäki -> Tampere, 27 Oct 2026.

Run: python -m unittest discover -s conductor/tests
"""

import copy
import datetime
import json
import pathlib
import sys
import time
import unittest

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE.parent))

import conductor as c  # noqa: E402

TRAIN = json.loads((HERE / "ic148.json").read_text(encoding="utf-8"))
STATIONS = {
    s["stationShortCode"]: {"name": s["stationName"].removesuffix(" asema"), "lat": s["latitude"], "lon": s["longitude"]}
    for s in json.loads((HERE / "stations.json").read_text(encoding="utf-8"))
}


def run(train, state=None):
    state = {} if state is None else state
    batch = c.Batch(STATIONS)
    c.process_train(train, state, STATIONS, {}, batch)
    spans = [s for group in batch.spans.values() for s in group]
    return spans, batch, state


def by_name(spans, name):
    return [s for s in spans if s["name"] == name]


def attr(span, key):
    for a in span["attributes"]:
        if a["key"] == key:
            kind, value = next(iter(a["value"].items()))
            return int(value) if kind == "intValue" else value
    return None


class StopsTest(unittest.TestCase):
    def test_rows_are_paired_into_stops(self):
        stops = c.group_stops(TRAIN["timeTableRows"])
        self.assertEqual(len(stops), 20)
        self.assertIsNone(stops[0]["arr"])          # origin: departure only
        self.assertIsNone(stops[-1]["dep"])         # destination: arrival only
        self.assertTrue(all(s["arr"] and s["dep"] for s in stops[1:-1]))

    def test_cancelled_rows_are_skipped(self):
        rows = copy.deepcopy(TRAIN["timeTableRows"])
        rows[1]["cancelled"] = rows[2]["cancelled"] = True
        self.assertEqual(len(c.group_stops(rows)), 19)


class TraceTest(unittest.TestCase):
    def setUp(self):
        self.spans, self.batch, self.state = run(TRAIN)

    def test_shape(self):
        self.assertEqual(len(by_name(self.spans, "ride")), 19)
        self.assertEqual(len(by_name(self.spans, "stop")), 5)   # commercial stops
        self.assertEqual(len(by_name(self.spans, "pass")), 14)  # timing points passed through
        self.assertEqual(len({s["traceId"] for s in self.spans}), 1)

    def test_parenting_builds_service_graph_edges(self):
        root = [s for s in self.spans if "parentSpanId" not in s]
        self.assertEqual(len(root), 1)
        rides = {s["spanId"]: s for s in by_name(self.spans, "ride")}
        self.assertTrue(all(s["parentSpanId"] == root[0]["spanId"] for s in rides.values()))
        for server in by_name(self.spans, "stop") + by_name(self.spans, "pass"):
            self.assertEqual(server["kind"], c.KIND_SERVER)
            self.assertEqual(rides[server["parentSpanId"]]["kind"], c.KIND_CLIENT)

    def test_rides_and_stops_live_in_their_stations(self):
        tampere = self.batch.spans["TPE"]
        self.assertEqual({s["name"] for s in tampere}, {"stop", "late"})
        self.assertEqual(attr(self.batch.spans["PM"][0], "rail.to"), "Naarajärvi")
        self.assertEqual(attr(self.batch.spans["PM"][0], "rail.segment"), "Pieksämäki → Naarajärvi")
        resource = {a["key"]: a["value"] for a in self.batch.resource("TPE")}
        self.assertEqual(resource["service.name"], {"stringValue": "Tampere"})

    def test_late_arrivals_are_errors_from_five_minutes(self):
        errors = [attr(s, "delay.minutes") for s in self.spans
                  if s["kind"] == c.KIND_SERVER and s["status"]["code"] == c.STATUS_ERROR]
        self.assertEqual(len(errors), 11)
        self.assertTrue(all(d >= 5 for d in errors))

    def test_late_span_runs_from_schedule_to_reality(self):
        late = by_name(self.spans, "late")
        self.assertTrue(late)
        for span in late:
            self.assertGreaterEqual(int(span["endTimeUnixNano"]) - int(span["startTimeUnixNano"]), 60 * 10**9)

    def test_root_is_the_timetable(self):
        root = next(s for s in self.spans if "parentSpanId" not in s)
        self.assertEqual(root["name"], "IC 148 Pieksämäki → Tampere")
        self.assertEqual(attr(root, "train.pick"),
                         f"IC 148 Pieksämäki → Tampere, 27 Oct|{root['traceId']}")
        self.assertEqual(root["status"], {"code": c.STATUS_OK})
        planned = c.ns(TRAIN["timeTableRows"][-1]["scheduledTime"])
        self.assertEqual(int(root["endTimeUnixNano"]), planned)
        # 6 min late: the last stop ends after the timetable does
        final = next(s for s in self.spans if attr(s, "journey.final"))
        self.assertGreater(int(final["startTimeUnixNano"]), planned)
        self.assertEqual(final["status"], {"code": c.STATUS_ERROR, "message": "6 min late"})

    def test_delay_cause_becomes_span_event(self):
        jas = next(s for s in self.batch.spans["JÄS"] if s["name"] == "stop")
        self.assertEqual(jas["events"][0]["name"], "delay cause")
        self.assertEqual(attr(jas["events"][0], "cause.category"), "Traffic control")

    def test_every_span_has_a_plain_language_label(self):
        self.assertTrue(all(attr(s, "label") for s in self.spans))
        root = next(s for s in self.spans if "parentSpanId" not in s)
        self.assertRegex(attr(root, "label"), r"^Timetable: leaves \d\d:\d\d, due at \d\d:\d\d$")
        self.assertRegex(attr(by_name(self.spans, "ride")[0], "label"), r"^Pieksämäki → Naarajärvi, \d+ min")
        final = next(s for s in self.spans if attr(s, "journey.final"))
        self.assertRegex(attr(final, "label"), r"^Stopped .* at Tampere.*, 6 min late$")
        self.assertTrue(all(attr(s, "label").startswith("Passed ") for s in by_name(self.spans, "pass")))
        self.assertTrue(all(attr(s, "label").startswith("Due ") for s in by_name(self.spans, "late")))

    def test_label_wording(self):
        self.assertEqual(c.duration_text(53), "53 s")
        self.assertEqual(c.duration_text(31 * 60 + 8), "31 min")
        self.assertEqual(c.duration_text(14 * 3600 + 15 * 60), "14 h 15 min")
        self.assertEqual(c.delay_text(0), "on time")
        self.assertEqual(c.delay_text(-2), "2 min early")
        self.assertEqual(c.ride_label("A", "B", 600, 2), "A → B, 10 min, lost 2 min")
        self.assertEqual(c.ride_label("A", "B", 600, -1), "A → B, 10 min, made up 1 min")
        self.assertEqual(c.stop_label(True, "Tampere", 120, 6, "3"), "Stopped 2 min at Tampere (track 3), 6 min late")
        self.assertEqual(c.clock(c.ns("2026-10-27T16:00:00Z")), "18:00")  # UTC+2 in late October

    def test_made_up_time_is_positive(self):
        for ride in by_name(self.spans, "ride"):
            gained, recovered = attr(ride, "delay.gained_minutes"), attr(ride, "delay.recovered_minutes")
            self.assertEqual(recovered, -gained if gained < 0 else None)
        self.assertTrue(any(attr(r, "delay.recovered_minutes") for r in by_name(self.spans, "ride")))

    def test_train_info_counts_causes_and_running(self):
        entry = {}
        c.update_train_info(entry, TRAIN)
        self.assertEqual(entry["causes"], {"Traffic control": 1})
        self.assertEqual(entry["category"], "Long-distance")
        self.assertIs(entry["running"], False)

    def test_announcements_only_for_commercial_stops(self):
        self.assertEqual(len(self.batch.logs), 5)
        self.assertEqual(self.batch.logs[-1]["body"]["stringValue"],
                         "IC 148 Pieksämäki → Tampere arrived at Tampere 6 min late, track 5")

    def test_payload_is_otlp_json(self):
        payload = json.loads(json.dumps(self.batch.traces_payload()))
        self.assertEqual(len(payload["resourceSpans"]), 21)  # 20 stations + VR
        self.assertEqual(len(self.spans[0]["traceId"]), 32)
        self.assertEqual(len(self.spans[0]["spanId"]), 16)


class IncrementalTest(unittest.TestCase):
    def test_second_poll_emits_nothing(self):
        _, _, state = run(TRAIN)
        spans, batch, _ = run(TRAIN, state)
        self.assertEqual(spans, [])
        self.assertEqual(batch.logs, [])

    def test_train_on_the_way_then_arrived(self):
        on_the_way = copy.deepcopy(TRAIN)
        for row in on_the_way["timeTableRows"][20:]:   # somewhere after Jyväskylä
            row.pop("actualTime", None)
        first, _, state = run(on_the_way)
        self.assertTrue(state["root"])                 # sent at departure
        self.assertEqual(sum("parentSpanId" not in s for s in first), 1)

        rest, _, state = run(TRAIN, state)
        self.assertTrue(all("parentSpanId" in s for s in rest))
        ids = [s["spanId"] for s in first + rest]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(by_name(first + rest, "ride")), 19)

    def test_not_departed_yet(self):
        train = copy.deepcopy(TRAIN)
        for row in train["timeTableRows"]:
            row.pop("actualTime", None)
        spans, _, state = run(train)
        self.assertEqual(spans, [])
        self.assertFalse(state.get("root"))

    def test_cancelled_before_departure(self):
        train = copy.deepcopy(TRAIN)
        train["cancelled"] = True
        for row in train["timeTableRows"]:
            row["cancelled"] = True
            row.pop("actualTime", None)
        spans, batch, _ = run(train)
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0]["status"], {"code": c.STATUS_ERROR, "message": "cancelled"})
        self.assertEqual(batch.logs[0]["body"]["stringValue"], "IC 148 Pieksämäki → Tampere is cancelled")

    def test_cancelled_on_the_way(self):
        _, _, state = run(TRAIN)
        train = copy.deepcopy(TRAIN)
        train["cancelled"] = True
        spans, batch, _ = run(train, state)
        self.assertEqual([s["name"] for s in spans], ["cancelled"])
        self.assertEqual(len(batch.logs), 1)

    def test_stop_waits_for_departure(self):
        train = copy.deepcopy(TRAIN)
        rows = train["timeTableRows"]
        rows[2].pop("actualTime")                      # arrived at the 2nd station, not left yet
        for row in rows[3:]:
            row.pop("actualTime", None)
        spans, _, _ = run(train)
        self.assertEqual([s["name"] for s in spans], [train["trainType"] + " 148 Pieksämäki → Tampere"])

    def test_refresh_stops_trains_that_left_the_api(self):
        running = copy.deepcopy(TRAIN)
        running["runningCurrently"] = True
        state = {"version": 0, "trains": {"2026-01-01/1": {"running": True, "category": "Commuter"}}}
        m = c.Metrics({})
        c.refresh_train_info(state, m, trains=[running])
        key = f"{TRAIN['departureDate']}/{TRAIN['trainNumber']}"
        self.assertFalse(state["trains"]["2026-01-01/1"]["running"])   # finished while we were down
        self.assertTrue(state["trains"][key]["running"])
        self.assertEqual(dict(m.running), {"Long-distance": 1})

    def test_one_broken_train_does_not_stop_the_poll(self):
        broken = copy.deepcopy(TRAIN)
        broken["trainNumber"] = 999
        del broken["timeTableRows"][3]["scheduledTime"]
        sent = []
        orig_get, orig_send = c.get_json, c.send
        c.get_json, c.send = (lambda path: [broken, TRAIN]), sent.append
        try:
            m = c.Metrics({})
            with self.assertLogs("conductor", "ERROR"):
                state = c.poll_once({"version": 0, "trains": {}}, STATIONS, {}, m)
        finally:
            c.get_json, c.send = orig_get, orig_send
        self.assertEqual(m.counters["train_errors"], 1)
        self.assertEqual(state["version"], TRAIN["version"])
        self.assertGreater(len(sent[-1]), 40)               # the good train's spans still went out



class PositionTest(unittest.TestCase):
    def setUp(self):
        self.key = f"{TRAIN['departureDate']}/{TRAIN['trainNumber']}"
        self.entry = {}
        c.update_train_info(self.entry, TRAIN, STATIONS)
        self.entry["running"] = True
        self.now = 1_800_000_000

    def loc(self, number=None, age=10, coords=(25.123456, 61.987654)):
        ts = datetime.datetime.fromtimestamp(self.now - age, datetime.timezone.utc)
        return {"trainNumber": number or TRAIN["trainNumber"], "departureDate": TRAIN["departureDate"],
                "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "speed": 87,
                "location": {"type": "Point", "coordinates": list(coords)}}

    def test_name_and_delay_from_latest_timing_point(self):
        self.assertEqual(self.entry["name"], "IC 148 Pieksämäki → Tampere")
        self.assertEqual(self.entry["delay"], 6)   # arrived in Tampere 6 min late

    def test_position_of_a_running_train(self):
        state = {"trains": {self.key: self.entry}}
        [p] = c.train_positions(state, [self.loc(), self.loc(number=1)], self.now)  # train 1 is not followed
        self.assertEqual((p["lat"], p["lon"]), (61.98765, 25.12346))              # GeoJSON order is lon, lat
        self.assertEqual(p["trace_id"], c.hex_id(self.key))
        self.assertEqual((p["speed"], p["delay"], p["train"]), (87, 6, "IC 148 Pieksämäki → Tampere"))

    def test_stale_fix_and_finished_train_are_left_out(self):
        state = {"trains": {self.key: self.entry}}
        self.assertEqual(c.train_positions(state, [self.loc(age=c.LOCATION_MAX_AGE_S + 1)], self.now), [])
        self.entry["running"] = False
        self.assertEqual(c.train_positions(state, [self.loc()], self.now), [])

    def test_position_metrics_keep_coordinates_out_of_labels(self):
        m = c.Metrics({})
        state = {"trains": {self.key: self.entry}}
        m.set_positions(c.train_positions(state, [self.loc()], time.time()))
        text = m.render()
        labels = f'{{train="IC 148 Pieksämäki → Tampere",train_category="Long-distance",trace_id="{c.hex_id(self.key)}"}}'
        self.assertIn(f"trainspotting_train_latitude{labels} 61.98765\n", text)
        self.assertIn(f"trainspotting_train_longitude{labels} 25.12346\n", text)
        self.assertIn(f"trainspotting_train_delay_minutes{labels} 6\n", text)
        m.set_positions([dict(p, ts=0) for p in m.positions])  # fetching failed for a long time
        self.assertNotIn("trainspotting_train_latitude{", m.render())


class MetricsTest(unittest.TestCase):
    def test_station_info_and_counters(self):
        stations = {"TPE": {"name": "Tampere", "lat": 61.4986, "lon": 23.7739, "passenger": True, "country": "FI"},
                    "X": {"name": 'Odd "name"', "lat": 1.0, "lon": 2.0, "passenger": False, "country": "FI"}}
        m = c.Metrics(stations)
        m.add(polls=2, spans=5)
        m.set_trains(running=["Commuter", "Commuter", "Long-distance"], causes={"Track work": 2})
        text = m.render()
        self.assertIn('trainspotting_trains_running{train_category="Commuter"} 2\n', text)
        self.assertIn('trainspotting_delay_causes_recent{category="Track work"} 2\n', text)
        self.assertIn('trainspotting_station_info{service="Tampere",station_code="TPE",station_lat="61.4986",'
                      'station_lon="23.7739",passenger="true",country="FI"} 1', text)
        self.assertIn('service="Odd \\"name\\""', text)
        self.assertIn("trainspotting_polls_total 2\n", text)
        self.assertIn("trainspotting_spans_total 5\n", text)
        self.assertTrue(text.endswith("\n"))


if __name__ == "__main__":
    unittest.main()
