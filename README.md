# 🚆 Trainspotting

**Distributed tracing for a whole country's railway. Every train in Finland is a trace, every
station is a microservice, and being late is a span.**

[![ci](https://github.com/jeti20/trainspotting-Finland/actions/workflows/ci.yml/badge.svg)](https://github.com/jeti20/trainspotting-Finland/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)
![Tempo 3.1](https://img.shields.io/badge/Tempo-3.1-F46800?logo=grafana&logoColor=white)
![Grafana 13.2](https://img.shields.io/badge/Grafana-13.2-F46800?logo=grafana&logoColor=white)
![Alloy 1.20](https://img.shields.io/badge/Alloy-1.20-F46800?logo=grafana&logoColor=white)
![Prometheus 3.15](https://img.shields.io/badge/Prometheus-3.15-E6522C?logo=prometheus&logoColor=white)
![Adapter](https://img.shields.io/badge/adapter-stdlib_Python,_no_dependencies-blue)

Tracing tools are built for one question: *a request went through twenty services; where did
it get slow?* A train journey asks the same thing. IC 27 leaves Helsinki, passes 60 timing
points, stops in Tampere and Seinäjoki and arrives in Oulu 9 minutes late. Where did it lose
those minutes?

Trainspotting reads Finland's live train data and sends it to **Grafana Tempo** as
OpenTelemetry traces. Nothing in the stack knows it is looking at trains, and it still works:

- Tempo's **service graph** rebuilds the Finnish rail network on its own, from traces.
- **Span metrics** carry station coordinates, so a map of every point trains passed draws
  the railway lines, and nobody has to draw them.
- **Exemplars** take you from a delay histogram to the exact train.
- **TraceQL** answers railway questions, such as which stretch of track trains lose the most time on.
- **Logs** in Loki work as station announcements, and each one opens its train's trace.
- **Where every train is right now** (GPS, every 30 s) sits on the same map as squares. The
  coordinates are Prometheus gauge *values*, not labels, so a moving train adds no new series.

![Dashboard](docs/img/dashboard.png)

## The mapping

| Microservices | Railway | In the trace |
|---|---|---|
| request | one train run (IC 27, 27 Oct) | trace, ID = `sha256(date/train number)` |
| service | station or timing point | OTLP resource, `service.name = "Tampere"` |
| outgoing call | travelling to the next station | `ride` span, kind `CLIENT`, in the departure station |
| handling a request | arriving at, standing at or passing a station | `stop` / `pass` span, kind `SERVER`, child of the ride |
| error | arriving late (Commuter ≥ 3 min, Long-distance ≥ 5 min) | `stop` status `ERROR`, message `"7 min late"` |
| latency | the delay itself | `late` span, from **scheduled** to **actual** arrival |
| exception | official delay cause ("Track work", "Traffic control") | span event `delay cause` |
| request timeout budget | the timetable | root span, from departure to the **planned** arrival |
| access log | station announcement | OTLP log with the train's `trace_id` |

Because every `ride` (CLIENT, station A) has a `stop`/`pass` child (SERVER, station B),
Tempo's metrics-generator records an edge **A → B** for every stretch of track a train
covers. The service graph ends up as the physical rail network (Explore → Tempo →
*Service Graph*). Request rate is trains per second, "response time" is how long trains
stood at the station, and failed requests are late arrivals. Two dashboard panels read
those edges directly: *Busiest stretches of track* and *Where do trains stand the longest?*.

## One train, as a trace

![S 88 Jyväskylä to Helsinki as a trace in Tempo](docs/img/trace.png)

*S 88 from Jyväskylä to Helsinki: 126 spans, 60 stations, 3 h 49 min. The text next to
each bar is the span's `label` attribute, a plain sentence such as "Stopped 4 min at Jämsä
(track 2), 2 min early", shown by the Tempo datasource setting `spanBar: {type: Tag, tag: label}`.*

The top bar (service `VR`) is the **timetable**. It starts when the train leaves and ends at
the planned arrival. Under it the stations follow one another: `ride` to the next station,
`stop` or `pass` at it, and a `late` span wherever the train arrived after schedule. When a
train runs late, its spans **stick out past the end of the timetable**, so you can see the
delay without reading a number. Click a red `stop` for the delay cause event, or use
*Logs for this span* to read the station announcements of that train.

## Follow one train

![Follow one train: S 88 Jyväskylä to Helsinki](docs/img/journey.png)

A second dashboard, **Trainspotting - follow one train**, takes one trace and shows it four
ways: how late the train was at each point (bar chart), the route on a map, a station-by-station
table and the raw trace, plus the train's station announcements from Loki. All of it comes from
TraceQL queries over a single trace (`{ trace:id = "$train" && (name = "stop" || name = "pass") }
| by(resource.service.name) | select(...)`), so the map and the chart need no other data source.
The only addition is a blue square on the map: the train's latest GPS position from Prometheus.
Open it from the **Follow one train** link, or click a train in the *Trains that arrived 5+
minutes late* table.

Why `by(resource.service.name)`: a train that is still running has its spans spread over many
Tempo blocks, and search returns only the part of the trace from one block (the one with the
most matches). Grouping by station makes every station its own result, so nothing goes missing.
Checked against the same traces fetched by ID: same number of spans.

### Walkthrough: from a late train to its whole trip

**Video (1 min, no sound):** [docs/video/follow-one-train.mp4](docs/video/follow-one-train.mp4),
the three steps below in one take. Recorded on 3 Dec 2026 with the night train PYO 274
Kemijärvi → Helsinki, which was 7 minutes late at Maksniemi.

**1. Find a late train and follow it.** On *Trainspotting - Finland's railway, traced*, scroll
to *Trains that arrived 5+ minutes late*, click the train and pick **Follow this train**. The
**Follow one train** dashboard opens with that train already chosen and the same time range.

![From the late trains table to Follow one train](docs/img/late-train-to-follow.gif)

**2. Read the trip.** The headline numbers (delay now, worst delay, stops, late arrivals), the
delay at every point along the way (hover a bar for the station and minutes), the route on the
map with the blue GPS square at the end, and the station-by-station table.

![Delay chart, route map and station-by-station table](docs/img/follow-one-train-tour.gif)

**3. Go down to the raw data.** The station announcements Loki has for this train, then the
trace itself. Click a span, here the 51-minute stop at Rovaniemi, to see every attribute:
delay, track, train category, station code and coordinates.

![Station announcements and the raw trace](docs/img/follow-one-train-trace.gif)

To record it again after changing the dashboards: `python scripts/record-demo.py "PYO 274"`
(needs `pip install playwright && playwright install chromium`, the stack running on
localhost:3000, and a train that is in the late trains table at the time).

## Are the train positions right?

The squares come from Digitraffic's `/train-locations/latest` (the trains' own GPS), checked
twice on 3 Dec 2026:

- **Against the timetable:** every train with a position (41 of 41) was within 2.2 km of the
  straight line between the last timing point it passed and the next one (median 0.2 km).
- **Against [junat.net](https://www.junat.net/trains/live-map)**, a separate live train map:
  15 of 15 positions lay between the previous stop and the "next stop" it shows, and 11 of 13
  delays agreed within a minute. The two that did not were trains standing at a station: one
  side counted the late arrival, the other the on-time departure.

Not every train sends GPS: about two thirds of the passenger trains running at the time had a
fix. A train without one has no square, and its trace still shows the last station it reached.

## What's on the dashboard

| Panel | Built from | What it shows |
|---|---|---|
| *How to read this page* | text | what the colours and dots mean, and what counts as late, in plain language |
| Headline numbers | Prometheus (recording rules on span metrics + conductor) | trains on the move right now, arrivals and late arrivals in the last hour, share on time per category |
| *Trains right now, and stations where trains arrive late* | Prometheus, geomap, 4 layers | squares: every passenger train with a GPS fix from the last 5 minutes, coloured by minutes late; hover for speed and a link to **Follow one train**. Grey dots: every point on the track a train passed, which together draw the rail lines. Coloured circles: passenger stations by share of late arrivals. Faint circles: passenger stations where no train stopped in the period (the only layer not from traces: Digitraffic's station list as `trainspotting_station_info`). Coordinates are resource attributes that go into span metrics as labels (`station_lat`, `station_lon`) |
| *How late were late trains?* | Prometheus heatmap + **exemplars** | delay distribution over time; each blue dot is a real train, and clicking it opens its trace |
| *Where do trains lose time?* | **TraceQL metrics** | stretches of track where trains added the most minutes of delay |
| *Trains that arrived 5+ minutes late* | **TraceQL search** (spans table) | train, route, station, minutes late; click a train to show it below |
| *Station announcements* | Loki (OTLP logs) | "IC 27 Helsinki → Oulu arrived at Tampere 7 min late, track 3"; each line opens its train |
| *Share of trains on time, through the day* | Prometheus recording rule | punctuality per category, as a time series |
| *Busiest stretches of track* | Tempo **service graph** metrics | top 10 edges `client → server` by trains |
| *Where do trains stand the longest?* | Tempo **service graph** metrics | average dwell time = the "server response time" of a station |
| *Why were trains late?* | conductor metric `trainspotting_delay_causes_recent` | official delay causes ("Traffic control", "Track", "Passenger service"...) of today's and yesterday's trains |
| *Where do trains catch up?* | **TraceQL metrics** | the mirror of *lose time*: stretches where late trains made up the most minutes (`span.delay.recovered_minutes`) |
| *Busiest stations* | span metrics | stops per station |
| *Behind the scenes* (row) | conductor + Tempo self-metrics | seconds since the last update from Digitraffic, failed polls, spans per minute sent by the conductor vs received by Tempo |
| *One train's trip* | Tempo trace view | the train picked in the **Train** menu (filled from Tempo tag values) or in the table; the panel links to **Follow one train** |

## TraceQL cookbook

Paste these into **Explore → Tempo**. All of them were run against live data.

```traceql
// Trains that arrived 15+ minutes late somewhere
{ name = "late" && duration > 15m }

// Late arrivals at Helsinki
{ resource.service.name = "Helsinki" && name = "stop" && status = error }

// Where the delay is born: legs on which a train lost 3+ minutes
{ name = "ride" && span.delay.gained_minutes >= 3 }

// Structural query: long-distance trains with a leg that lost 3+ minutes
{ resource.service.name = "VR" && span.train.category = "Long-distance" }
  > { name = "ride" && span.delay.gained_minutes >= 3 }

// Trains that stopped in both Pasila and Tampere
{ resource.service.name = "Pasila" } && { resource.service.name = "Tampere" }

// Delays with an official cause, e.g. traffic control
{ event.cause.category = "Traffic control" }

// Trains that reached their final station on time
{ span.journey.final = true && status = ok }

// Night trains (PYO = "pikajuna, yöjuna")
{ span.train.type = "PYO" }
```

TraceQL **metrics** (Explore → Tempo → *Metrics*):

```traceql
// p90 delay per train category
{ name = "late" } | quantile_over_time(duration, .9) by (span.train.category)

// Average arrival delay per train type (IC, S, PYO, commuter lines...)
{ name = "stop" } | avg_over_time(span.delay.minutes) by (span.train.type)

// Minutes of delay added per stretch of track, top 10
{ name = "ride" && span.delay.gained_minutes > 0 }
  | sum_over_time(span.delay.gained_minutes) by (span.rail.segment) | topk(10)
```

## How it works

```
Digitraffic (Fintraffic)        conductor                 Alloy                  Tempo 3
/live-trains?version=N  ──────> train -> spans  ──OTLP──> receiver ─traces─────> live-store, blocks
every 30 s, only changed        station -> resource       batch   ─logs──┐       metrics-generator
trains (incremental)            delay -> span                            │         service-graphs
                                announcement -> log                      v         span-metrics ──remote_write──> Prometheus 3
                                                                       Loki 3                     + exemplars    recording rules
                                                                                                                     │
                                Grafana 13 <────────────────── Tempo, Loki, Prometheus ─────────────────────────────┘
```

- **conductor** (`conductor/conductor.py`, ~400 lines, Python standard library only) is the
  only code. It asks Digitraffic for trains changed since the last `version`, works out which
  stops were completed since then, and posts OTLP/JSON to Alloy. It keeps no SDK and no
  in-memory spans: trace and span IDs are hashes of *train + stop*, so a span sent at 8:00
  and one sent at 13:00 end up in the same trace, and a span sent twice is deduplicated.
  It keeps a small state file (API `version` plus stops already sent), saved only after a
  successful send. On `:9464/metrics` it exposes its own counters (polls, errors, spans and announcements sent,
  time of the last successful poll), trains running right now per category
  (`trainspotting_trains_running`), official delay causes of today's and yesterday's trains
  (`trainspotting_delay_causes_recent`), and the station list from Digitraffic as an info metric,
  `trainspotting_station_info{service, station_code, station_lat, station_lon, passenger}`.
- **Alloy** is the single OTLP entry point. It batches, sends traces to Tempo over gRPC and
  logs to Loki's native OTLP endpoint.
- **Tempo** stores the traces and runs the **metrics-generator**:
  - `service-graphs` builds the rail network (`traces_service_graph_request_total{client="Pasila", server="Helsinki"}`);
  - `span-metrics` is filtered to drop root spans (one name per train would mean one series per
    train). Its extra dimensions are `train.category` and `station.code/lat/lon`, all fixed per
    station, so there is no churn. Buckets are 30 s to 2 h, because rail is measured in minutes.
  - `metrics_ingestion_time_range_slack: 30m`, because a ride is reported only after the train
    leaves the next station.
- **Prometheus** receives the metrics via remote_write with exemplars, and computes the station
  and network numbers in recording rules (unit-tested with promtool).
- **Grafana** wires the signals together: exemplar → trace, trace → announcements (Loki),
  announcement → trace (derived field on `trace_id`), station → its metrics.

## Run it

Requirements: Docker with Compose. Nothing else, and no API key.

```bash
cp .env.example .env        # optional, every value has a default
docker compose up -d --build
```

| What | URL |
|---|---|
| Grafana (home dashboard) | <http://localhost:3000> |
| Prometheus | <http://localhost:9090> |
| Alloy component graph | <http://localhost:12345> |

On first start the conductor sends the whole current day (~480 trains, ~17,000 spans) so
there is something to look at straight away. Those traces are searchable after ~15 minutes
(see the [problem log](docs/dziennik-problemow.md#11-wyszukiwanie-w-tempo-nie-widziało-pociągów-z-backfillu)).
Metrics and announcements come only from live trains, so the headline numbers fill in during
the first hour. Finland is UTC+2/+3, and there are few trains between 01:00 and 05:00 local time.

To trace freight trains as well: `TRAIN_CATEGORIES=Long-distance,Commuter,Cargo` in `.env`.

### Checks (also in CI)

```bash
docker compose run --rm conductor-test   # 28 unit tests on a real train (IC 148 Pieksämäki → Tampere)
docker compose run --rm promtool         # Prometheus config + rules
docker compose run --rm promtool-test    # recording rule unit tests
docker compose run --rm alloy-validate
docker compose run --rm tempo-verify
docker compose run --rm loki-verify
```

### Running it 24/7 on a server

Every service has `restart: unless-stopped` and the data has a retention limit (Tempo and Loki
7 days, Prometheus 30 days), so the stack can run unattended. On Ubuntu:

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo systemctl enable docker            # containers come back after a reboot

git clone https://github.com/jeti20/trainspotting-Finland.git
cd trainspotting-Finland
cp .env.example .env
```

In `.env`, set `GF_SECURITY_ADMIN_PASSWORD`, set `GF_RENDERER_TOKEN` (e.g. `openssl rand -hex 24`)
and set `GF_ANONYMOUS_ROLE=Viewer`, so visitors can look but not edit. Leave `BIND_ADDR=127.0.0.1`.
Then start it:

```bash
docker compose up -d --build
docker compose logs -f conductor        # first trains after ~30 s
```

The ports listen on localhost only. Pick one of these to reach Grafana:

- **Just you:** an SSH tunnel, `ssh -L 3000:localhost:3000 user@server`, then open <http://localhost:3000>.
- **Public link:** a reverse proxy with HTTPS in front of port 3000, e.g. Caddy
  (`/etc/caddy/Caddyfile`):

  ```
  trains.example.com {
      reverse_proxy 127.0.0.1:3000
  }
  ```

  Set `GF_ROOT_URL=https://trains.example.com` in `.env` and run `docker compose up -d` again.
  Open only 22, 80 and 443 in the firewall (`ufw allow OpenSSH && ufw allow 80,443/tcp && ufw enable`).

To update: `git pull && docker compose up -d --build`. Plan for about 2-4 GB of RAM (check with
`docker stats`). `renderer` (headless Chromium) is the easiest one to drop if memory is tight,
since it is only needed for PNG export.

## Repository layout

```
conductor/            the adapter (Dockerfile, conductor.py, tests/ with a real train as fixture)
alloy/config.alloy    OTLP in, traces -> Tempo, logs -> Loki
tempo/tempo.yaml      monolithic Tempo 3 + metrics-generator
loki/loki.yaml
prometheus/           prometheus.yml, rules/trains.yml, tests/rules_test.yml
grafana/              provisioning (datasources wired to each other) + 2 dashboards
docs/                 screenshots, problem log (Polish)
```

## Limitations

- Timing points report actual times with ~1 minute resolution, and some small ones report
  none. The conductor then joins the stations either side into one longer `ride`.
- A train whose last timing point never reports an actual time keeps its trace open. The
  timetable root span is still there, so nothing is "missing".
- Delay causes are attached only when traffic control records them, often after the train
  has passed. A cause recorded after its stop was sent is not added later.
- Digitraffic publishes delay cause names only in Finnish. The 15 main categories are
  translated in the conductor, and the detailed cause stays in Finnish (`cause.detail`).

## Problems and fixes

Everything that went wrong while building this, and why: [docs/dziennik-problemow.md](docs/dziennik-problemow.md) (Polish).

## Data and licence

Train data: **Fintraffic / [digitraffic.fi](https://www.digitraffic.fi/en/railway-traffic/), licence [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)**.
Requests carry the `Digitraffic-User: trainspotting-portfolio` header, as Digitraffic asks.
Station coordinates come from the same API's station metadata.

Code and configuration: [MIT](./LICENSE).
