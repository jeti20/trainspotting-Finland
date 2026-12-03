# Dziennik problemów

Problemy napotkane przy budowie Trainspotting, ich przyczyny i rozwiązania - w kolejności występowania.

---

## 1. Pociąg trwa godzinami, a trace musi być jeden

**Problem.** Trace pociągu IC 27 Helsinki → Oulu zbiera spany przez ~6 godzin, z setek
osobnych odpytań API. SDK OpenTelemetry generuje losowe `trace_id`/`span_id` i zakłada, że
cały trace powstaje w jednym procesie, w jednym "żądaniu".

**Rozwiązanie.** Conductor nie używa SDK, tylko sam składa OTLP/JSON i wysyła go przez HTTP.
Identyfikatory są **deterministyczne**:
`trace_id = sha256("2026-10-27/27")`, `span_id = sha256("2026-10-27/27/<nr przystanku>/ride")`.
Spany wysłane o 8:00 i o 13:00 trafiają do tego samego trace'u. Gdy coś pójdzie nie tak
i span zostanie wysłany drugi raz (restart, błąd sieci), ma to samo ID, a Tempo deduplikuje
go przy odczycie.

## 2. "&lt;root span not yet received&gt;" dla każdego jadącego pociągu

**Objaw.** Pierwsza wersja wysyłała root span (cała podróż) dopiero po przyjeździe na stację
końcową, bo dopiero wtedy znany jest czas końca. W wyszukiwaniu Tempo każdy jadący pociąg
miał nazwę `<root span not yet received>`, więc tabela spóźnionych pociągów była nieczytelna.

**Rozwiązanie.** Root span jest teraz **rozkładem jazdy**. Wysyła się go w chwili odjazdu
z pierwszej stacji, a kończy o *planowanej* godzinie przyjazdu, bo ta jest znana od początku.
Stan faktyczny pokazują dzieci tego spanu. Efekt uboczny okazał się zaletą: w widoku
waterfall spany spóźnionego pociągu **wystają poza belkę rozkładu**, więc opóźnienie widać
od razu, bez czytania liczb. Status `ERROR` niesie span ostatniego przystanku
(`journey.final = true`).

## 3. Metrics-generator odrzucił 95% spanów

**Objaw.** Po pierwszym starcie Tempo przyjęło 17 244 spany, ale w Prometheusie było tylko
kilkaset wywołań.
`tempo_metrics_generator_spans_discarded_total{reason="outside_metrics_ingestion_slack"} 16348`.

**Przyczyna.** Metrics-generator liczy metryki tylko ze spanów, których `end time` mieści się
w `metrics_ingestion_time_range_slack` (domyślnie **30 s**) od teraz. U nas:
- przy starcie conductor wysyła stan całego dnia (backfill), więc spany mają po kilka godzin;
- nawet na żywo przejazd A→B (`ride`) wysyłany jest dopiero po odjeździe ze stacji B, bo
  span postoju potrzebuje czasu odjazdu. Koniec `ride` jest więc starszy o czas postoju plus
  odstęp między odpytaniami API.

**Rozwiązanie.** `metrics_ingestion_time_range_slack: 30m`. Backfill nadal nie wchodzi do
metryk i tak ma być: licznik "pociągi w ostatniej godzinie" nie powinien nagle dostać
całego dnia naraz. Trace'y z backfillu są w Tempo i można je wyszukiwać.

## 4. Loki odrzucił komunikaty z backfillu

**Objaw.** Alloy:
`entry too far behind, entry timestamp is: 2026-10-27T14:20:55Z, oldest acceptable timestamp is: 2026-10-27T16:30:19Z`,
`dropped_items=2116`.

**Przyczyna.** Wszystkie komunikaty idą do jednego strumienia (`service_name="station-announcements"`).
Loki przyjmuje wpisy spoza kolejności tylko w oknie ~1 h (`max_chunk_age / 2`) od najnowszego
wpisu w strumieniu. Backfill wysłał wpisy z całego dnia w przypadkowej kolejności.

**Rozwiązanie.** Komunikat ("IC 27 arrived at Tampere 7 min late") powstaje tylko dla przyjazdów
z ostatnich 15 minut (`ANNOUNCE_WINDOW_S`). Starsze przyjazdy dostają spany, ale nie dostają
komunikatów, bo komunikat sprzed 5 godzin i tak nie jest już informacją.

## 5. Service graph: stacja = mikroserwis

**Problem.** Service graph w Tempo łączy span `CLIENT` z jego dzieckiem `SERVER` z *innego*
serwisu w krawędź A → B. Para musi dotrzeć do Tempo w oknie `wait` (domyślnie 10 s).

**Rozwiązanie.**
- `ride` = `CLIENT` w serwisie stacji odjazdu, jego dziecko `stop`/`pass` = `SERVER` w serwisie
  stacji przyjazdu. `service.name` to nazwa stacji (zasób OTLP = stacja).
- Oba spany powstają w tym samym wywołaniu i lecą jednym żądaniem OTLP, a batch processor
  w Alloy ich nie rozdziela.
- Wszystkie punkty pomiarowe (także te, przez które pociąg tylko przejeżdża, `pass`) są
  węzłami, więc graf odtwarza **fizyczną sieć torów**, a nie siatkę połączeń handlowych.
  Z samymi przystankami pociągi pospieszne i osobowe rysowałyby krzyżujące się krawędzie.

## 6. Domyślne buckety histogramów są w milisekundach

**Objaw.** Wszystkie przejazdy i opóźnienia lądowały w buckecie `+Inf` (domyślne buckety
Tempo kończą się na 16,384 s).

**Rozwiązanie.** Własne buckety `[30, 60, 120, 180, 300, 600, 900, 1800, 3600, 7200]` s dla
`span_metrics` i `service_graphs`. Kolej mierzy się w minutach.

## 7. Root span = nowa seria na każdy pociąg

**Problem.** Root span ma nazwę pociągu ("IC 27 Helsinki → Oulu"), żeby wyszukiwarka Tempo była
czytelna. Ale `span_name` to wymiar span-metrics, więc każdy pociąg byłby nową serią w Prometheusie.

**Rozwiązanie.** Rooty mają `service.name = VR` i są wykluczone z metryk:
`span_metrics.filter_policies.exclude` na `resource.service.name = VR`. Pozostałe nazwy
spanów są stałe (`ride`, `stop`, `pass`, `late`), a pociąg jest w atrybutach. Dodatkowe
wymiary to `train.category` (2 wartości) i `station.code/lat/lon` (1:1 ze stacją), więc
nie ma churnu.

## 8. Odwołany pociąg znikał bez śladu

**Objaw.** Dla pociągu z `cancelled: true` nie powstawał żaden span.

**Przyczyna.** W odwołanym pociągu *każdy* wiersz rozkładu ma `cancelled: true`, a funkcja
grupująca wiersze w przystanki pomijała odwołane wiersze. Zostawała pusta lista, a funkcja
kończyła się na `len(stops) < 2`.

**Rozwiązanie.** `group_stops(rows, keep_cancelled=True)` dla odwołanych pociągów (trasa jest
potrzebna do nazwy). Pociąg odwołany przed odjazdem dostaje root span z `ERROR "cancelled"`.
Pociąg odwołany w trakcie dostaje span-dziecko `cancelled`. W obu przypadkach powstaje
komunikat `ERROR` w Loki. Pokryte testami.

## 9. Exemplary nie linkowały do Tempo

**Objaw.** Kropki (exemplary) na heatmapie były widoczne, ale kliknięcie nie otwierało pociągu.

**Przyczyna.** Metrics-generator dołącza exemplary z etykietą `traceID`, a nie `trace_id`
(sprawdzone przez `/api/v1/query_exemplars`).

**Rozwiązanie.** W datasource Prometheus: `exemplarTraceIdDestinations: [{name: traceID, ...}]`.

## 10. Przyczyny opóźnień tylko po fińsku

**Problem.** `/metadata/cause-category-codes` zwraca tylko nazwy fińskie
("Ratatyö", "Liikenteenhoito"...). API nie ma wersji angielskiej.

**Rozwiązanie.** 15 kategorii głównych przetłumaczonych statycznie w conductorze (`CAUSES_EN`,
np. `R` → "Track work"). Szczegółowa przyczyna (47 kodów) zostaje po fińsku w atrybucie
`cause.detail` zdarzenia spanu.

## 11. Wyszukiwanie w Tempo "nie widziało" pociągów z backfillu

**Objaw.** Kilka minut po starcie `{ }` zwracało ~38 trace'ów, choć Tempo przyjęło ~280.
Wcześniej to samo zapytanie znajdowało więcej.

**Przyczyna.** W Tempo 3 query-frontend dzieli zapytanie: ostatnie `query_backend_after`
(15 min) obsługuje live-store, a starsze dane backend. Live-store zwraca tylko trace'y,
których spany są z ostatnich 15 min. Bloki z backfillu mają w `meta.json` czas
**przyjęcia** (spany starsze niż `ingestion_time_range_slack` = 2 min są do niego
przycinane), więc przez pierwsze ~15 min nie należą też do części backendowej.

**Rozwiązanie.** To stan przejściowy tylko po pierwszym starcie. Trace'y z backfillu stają się
widoczne, gdy blok "zestarzeje się" o 15 min. Żywe pociągi zawsze mają świeże spany.
Dodatkowo `blocklist_poll: 1m` (domyślnie 5 min), żeby nowe bloki szybciej trafiały do
wyszukiwania.

## 12. Duże żądanie OTLP przy starcie

**Problem.** Pierwsze odpytanie API zwraca ~480 pociągów, z których powstaje ~17 000 spanów,
czyli ~7 MB JSON w jednym żądaniu.

**Rozwiązanie.** Wysyłka partiami co 2000 spanów (`MAX_SPANS_PER_REQUEST`). Pociąg nigdy nie
jest dzielony między partie, więc para ride+stop zawsze jedzie razem (patrz pkt 5).
Stan (`version` API, wysłane przystanki) zapisywany jest dopiero po udanej wysyłce. Przy
błędzie następne odpytanie powtarza całość, a duplikaty są nieszkodliwe (pkt 1).

## 13. Drobiazgi narzędziowe

- **`tempo -config.verify`** bez wartości wypisuje pomoc i kończy się kodem 2. Flaga wymaga
  `-config.verify=true`. Sprawdzone, że na błędnym configu zwraca kod 1.
- **promtool i liczby zmiennoprzecinkowe**: `histogram_quantile` na `rate()` dało
  `7.500000000000002` zamiast `7.5`. Opcja `fuzzy_compare` nie zadziałała, więc test
  porównuje `round(..., 0.01)`.
- **Statystyki po świeżym starcie pokazują "no trains yet"**. Reguły liczą `increase(...[1h])`
  ze spanów na żywo, a backfill nie wchodzi do metryk (pkt 3). Pełne wartości pojawiają się
  po ~godzinie. W nocy (fiński czas) ruch jest mały.

## 14. Node graph (service map) pusty na dashboardzie

**Objaw.** Panel *service map* z Tempo pokazywał tylko legendę. Zrzut z grafana-image-renderer
pokazywał "Computing layout" i "159 nodes are hidden for performance reasons".

**Przyczyna.** Graf ma ~200 węzłów ułożonych w długie łańcuchy (linie kolejowe). Layout liczy
się w web workerze. Renderer robi zrzut przed jego końcem, a w prawdziwej przeglądarce węzły
lądują poza widocznym obszarem: w DOM było 326 kółek, na ekranie żadnego. Node graph nie ma
opcji "dopasuj do ekranu".

**Rozwiązanie.** Na dashboardzie nie ma już node graphu. Service graph zostaje w Explore
(Tempo → Service Graph), a jego metryki (`traces_service_graph_*`) zasilają dwa panele:
*Busiest stretches of track* i *Where do trains stand the longest?*.

## 15. Geomap: warstwa "Network" nic nie rysowała

**Próba.** Te same krawędzie service graphu narysowane na prawdziwej mapie przez warstwę
`network` geomapy. Ramka węzłów miała `id` i `lat`/`lon`, ramka krawędzi `source`/`target`.
Logikę rozpoznawania ramek sprawdziłem w kodzie Grafany: krawędzie to ramka z polem `source`.

**Wynik.** Dane były poprawne (widok tabeli w edycji panelu), a warstwa `markers` na tych samych
danych rysowała punkty, ale warstwa `network` nie rysowała nic i nie zgłaszała błędu.

**Rozwiązanie.** Dwie warstwy `markers`:
- szare kropki to każdy punkt pomiarowy, przez który przejechał pociąg (spany `SERVER`). Kropki
  same układają się w linie kolejowe, bo pociągi jeżdżą tylko po torach;
- kolorowe koła to stacje pasażerskie z udziałem spóźnionych przyjazdów.

## 16. joinByField psuje filtr warstwy geomapy

**Objaw.** Po złączeniu zapytań `late` i `arrivals` (rozmiar koła = liczba pociągów) warstwa
stacji z `filterData: byRefId "late"` rysowała cudze dane albo nic.

**Przyczyna.** Ramka wynikowa `joinByField` nie ma już refId `late`, więc filtr warstwy jej nie
znajduje.

**Rozwiązanie.** Bez złączenia: każda warstwa dostaje jedno zapytanie z kompletem pól, a koła
stacji mają stały rozmiar.

## 17. Wyszukiwanie: "&lt;root span not yet received&gt;" mimo wysłanego roota

**Objaw.** W tabeli spóźnionych pociągów długie pociągi (IC 408, PYO 274) nadal nie miały nazwy,
choć root span był wysłany przy odjeździe (pkt 2).

**Przyczyna.** Wyszukiwanie w Tempo czyta każdy blok osobno. Root pociągu jest w bloku sprzed
kilku godzin, a span `late`, który pasuje do zapytania, w bloku świeżym. Wynik z bloku bez roota
nie ma nazwy roota. Kompaktor łączy takie trace'y dopiero z czasem.

**Rozwiązanie.** Tabela w trybie *spans* zamiast *traces*. Nazwa pociągu (`train.name`) i trasa
(`train.route`) są atrybutami **każdego** spanu, więc wiersz jest czytelny niezależnie od bloku.

## 18. Panel "One train's trip" pusty po wejściu na dashboard

**Objaw.** Panel trace'a był pusty, dopóki nie wpisało się trace ID w pole tekstowe.

**Rozwiązanie.** Zmienna `train` typu *query* z Tempo (label values). Conductor dodaje do każdego
spanu atrybut `train.pick = "IC 27 Helsinki → Oulu, 27 Oct|<trace id>"`, a regex zmiennej
`/(?<text>[^|]+)\|(?<value>[0-9a-f]+)/` dzieli go na nazwę w menu i trace ID jako wartość.
Pierwszy pociąg z listy wybiera się sam.

Pułapka: w zapytaniu zmiennej Tempo `label` to nazwa atrybutu **bez** zakresu (`train.pick`,
nie `span.train.pick`). Grafana sama szuka zakresu w liście tagów, a z prefiksem zgłasza
`Scope for tag ... not found`.

## 19. Zrzuty ekranu do README

grafana-image-renderer robi zrzut, zanim panele z workerem albo kafelkami mapy skończą
rysowanie. Zrzuty w `docs/img` zrobiłem lokalnym Chrome przez `puppeteer-core` (skrypt poza
repozytorium): `waitUntil: networkidle2` plus kilka sekund czekania. Dashboard jest czytelny
dopiero po ~godzinie pracy stacku w ciągu dnia, bo metryki liczą się tylko z pociągów na żywo
(pkt 3).

## 20. "Dlaczego na mapie nie ma wszystkich stacji?"

**Pytanie.** Na [railsmaps.com](https://railsmaps.com/pl/finland/stations) stacji jest dużo więcej
niż na mapie dashboardu.

**Przyczyna.** Mapa rysowała tylko punkty, przez które w wybranym czasie przejechał pociąg:
- w nocy w ciągu godziny pociągi zatrzymały się na 66 z 209 stacji pasażerskich;
- metryki liczą się tylko z pociągów na żywo (pkt 3), więc świeży stack ma mało danych nawet
  dla 24 h;
- śledzone są tylko pociągi pasażerskie, więc linie wyłącznie towarowe nie pojawiają się wcale;
- Digitraffic zna 552 punkty w Finlandii (w tym 209 stacji pasażerskich), a railsmaps pokazuje też
  stacje zamknięte i przystanki, które nie są punktami pomiarowymi.

**Rozwiązanie.** Trzecia warstwa mapy: wszystkie stacje pasażerskie jako przygaszone koła pod
spodem. Puste koło oznacza, że w tym okresie żaden pociąg się tam nie zatrzymał. Dane pochodzą
ze spisu stacji Digitraffic, który conductor i tak pobiera przy starcie. Wystawia go Prometheusowi
na `:9464/metrics` jako `trainspotting_station_info{service, station_code, station_lat, station_lon, passenger, country}`,
razem z własnymi licznikami (odpytania, błędy, wysłane spany). To jedyna warstwa mapy, która
nie pochodzi z trace'ów, i tak jest opisana w tooltipie panelu.

## 21. Nowe panele: przyczyny opóźnień, odrabianie czasu, pociągi w trasie

**Przyczyny opóźnień: TraceQL nie wystarczył.** Przyczyna jest zdarzeniem (`delay cause`) w spanie
przystanku. Wyszukiwanie `{ event:name = "delay cause" }` znajduje takie pociągi, ale TraceQL
metrics (`count_over_time() by (event.cause.category)`) nie zwracało żadnej serii. Do tego
Digitraffic często dopisuje przyczynę **po** przejeździe pociągu, kiedy span jest już wysłany.

**Rozwiązanie.** Conductor liczy przyczyny z aktualnych danych każdego pociągu (przy każdej zmianie
pociągu w API) i wystawia gauge `trainspotting_delay_causes_recent{category}` dla pociągów z dziś
i wczoraj. Samo "dziś" zerowałoby panel o północy. Przy starcie conductor raz pobiera
`/live-trains?version=0` tylko po to, żeby uzupełnić te dane: nie wysyła wtedy spanów, więc nic się
nie liczy podwójnie.

**Odrabianie czasu: liczby ujemne.** `delay.gained_minutes < 0` z `bottomk` działało, ale panel
pokazywałby "-6 min". Grafana nie ma prostego "wartość bezwzględna" dla serii z etykietami (pole
wynikowe `calculateField` traci etykiety). Conductor dodaje więc do spanu `ride` atrybut
`delay.recovered_minutes` (dodatni, tylko gdy pociąg odrobił czas), a panel robi `topk`. Atrybut
istnieje od jego wprowadzenia, więc panel zapełnia się wraz z nowymi przejazdami. Nie wysyłałem
historii drugi raz, bo metrics-generator policzyłby świeże spany podwójnie.

**Pociągi w trasie.** API ma pole `runningCurrently`. Conductor zapisuje je w stanie pociągu
i wystawia `trainspotting_trains_running{train_category}`.

## 22. Trace czytelny tylko dla kogoś, kto zna model danych

**Objaw.** W widoku trace'a widać było same nazwy operacji (`ride`, `stop`, `pass`, `late`) i czasy
trwania. Żeby zrozumieć, co się stało na stacji, trzeba było klikać w span i czytać atrybuty.

**Rozwiązanie.** Conductor dodaje do każdego spanu atrybut `label` ze zdaniem po angielsku, np.
"Stopped 2 min at Pasila (track 6), 10 min late" albo "Helsinki → Pasila, 6 min, lost 1 min".
W datasource Tempo ustawienie `spanBar: {type: Tag, tag: label}` pokazuje ten tekst obok każdego
paska. Doszły 2 testy (22 razem).

## 23. Jeden pociąg w TraceQL obcięty do 100 spanów

**Objaw.** Zapytanie `{ trace:id = "..." && (name = "stop" || name = "pass") }` dla długiego pociągu
zwracało tylko część stacji.

**Przyczyna.** Tempo zwraca domyślnie najwyżej 100 spanów na spanset
(`query_frontend.search.max_spans_per_span_set`), a długi pociąg ma ich ponad 200.

**Rozwiązanie.** `max_spans_per_span_set: 1000` w `tempo/tempo.yaml`, a w zapytaniach paneli `spss: 1000`.

## 24. Transformacje tabeli spanów nie widziały pola `time`

**Objaw.** Sortowanie i zmiana nazw kolumn w panelach dashboardu "Follow one train" nie działały,
choć API (`/api/ds/query`) zwracało pole `time`.

**Przyczyna.** Przeglądarkowa część pluginu Tempo zmienia nazwę pola na **"Start time"** już po
odpowiedzi z backendu. Transformacje działają na tej nazwie, a nie na tej z API.

**Rozwiązanie.** W transformacjach używam `Start time`.

## 25. Mapa trasy pociągu za bardzo oddalona

**Objaw.** Geomap z widokiem `fit` pokazywał całą Finlandię, a trasa była małą kreską.

**Przyczyna.** W trybie `fit` parametr `zoom` nie jest przybliżeniem startowym, tylko
**maksymalnym**. Ustawione 5 nie pozwalało przybliżyć bardziej niż do całego kraju.

**Rozwiązanie.** `zoom: 11`: mapa dopasowuje się do trasy, a krótkie trasy podmiejskie nie są
przybliżane do pojedynczej ulicy.

## 26. Panel komunikatów Loki pusty dla wybranego pociągu

**Objaw.** Na dashboardzie "Follow one train" panel komunikatów pokazywał NO DATA.

**Przyczyna.** Zapytanie `{service_name="station-announcements"} | trace_id="$train"` było dobre
(`trace_id` jest w structured metadata z OTLP). Conductor wysyła komunikaty tylko o przyjazdach
widzianych na żywo (ostatnie 15 minut, pkt 4), a wybrany pociąg przejechał trasę, zanim conductor
wystartował. Jego przyjazdy są w trace'ie, ale nikt ich nie "ogłosił".

**Rozwiązanie.** Bez zmian w zapytaniu. Panel ma w tytule "(live arrivals only)", a w opisie
wyjaśnienie, skąd bierze się pusty wynik. Przeniosłem go też nad trace, bo pod długim trace'em
nikt by go nie zauważył.

Przy okazji zrzutów: `page.screenshot({clip})` w puppeteer domyślnie włącza
`captureBeyondViewport`. Grafana przerysowuje wtedy stronę i panele wychodzą puste. Pomaga
`captureBeyondViewport: false` i viewport wysoki na całą stronę.

## 27. "Trains on the move" zawyżone po restarcie conductora

**Objaw.** Po nocnej przerwie lokalny stack pokazywał 81 pociągów w trasie, a API Digitraffic
podawało 61.

**Przyczyna.** Flaga `running` w stanie zmienia się tylko wtedy, gdy API przyśle zmianę pociągu.
Pociąg, który skończył kurs, kiedy conductor nie działał (restart, wdrożenie, awaria), wypada
z `/live-trains`, zanim conductor zobaczy jego ostatnią aktualizację. W stanie zostaje
`running: true` aż do usunięcia wpisu po 2 dniach.

**Rozwiązanie.** Przy starcie i potem co 15 minut (`REFRESH_SECONDS`) conductor czyta pełną listę
(`version=0`), zeruje `running` wszystkim pociągom w stanie i ustawia go tylko tym, które API
podaje jako jadące. Test `test_refresh_stops_trains_that_left_the_api`.

Przy okazji: wyjątek przy jednym pociągu (np. brakujące pole w danych) przerywał cały poll.
Wersja nie szła do przodu, więc następny poll trafiał na ten sam pociąg, i tak w kółko: conductor
stałby w miejscu. Teraz taki pociąg jest pomijany z wpisem w logu i licznikiem
`trainspotting_train_errors_total`. Test `test_one_broken_train_does_not_stop_the_poll`.

## 28. Mapa trasy pokazywała tylko kawałek przejazdu

**Objaw.** Dla pociągu w trasie mapa i wykres "Follow one train" kończyły się gdzieś w połowie,
a trace otwarty po ID miał wszystkie stacje.

**Przyczyna.** Spany pociągu w trasie leżą w wielu blokach Tempo (conductor dosyła je przez
całą podróż). Wyszukiwanie TraceQL nie skleja części trace'a z różnych bloków: zostawia tę,
w której jest najwięcej trafień. Do tego `limit: 1` kończył szukanie na pierwszym bloku.

**Rozwiązanie.** `| by(resource.service.name)`: każda stacja to osobny spanset, więc wracają
części ze wszystkich bloków. Limit 100. Sprawdzone na ok. 20 pociągach (dalekobieżne,
podmiejskie, linia okrężna): liczba spanów z wyszukiwania = liczba spanów z trace'a po ID.

## 29. Warstwa mapy z pozycją pociągu nic nie rysowała

**Objaw.** Ramka z pozycją (lat, lon, km/h) była poprawna w danych panelu, ale niebieski
kwadrat się nie pojawiał. Bez błędów w konsoli.

**Przyczyna** (z kodu geomapy w Grafanie 13.2):
- `filterData` warstwy działa tylko wtedy, gdy jego tekst jest refId któregoś *zapytania*.
  RefId zrobiony przez transformację (`joinByField-now_latitude-...`) nie jest, więc filtr
  był po cichu pomijany i warstwa dostawała wszystkie ramki;
- warstwa markerów rysuje tylko **pierwszą** ramkę (`break` w pętli), a pierwsza była ramka
  trasy z Tempo, bez pól `lat`/`lon`.

Na głównej mapie zadziałało przypadkiem, bo kolejność ramek była inna.

**Rozwiązanie.** Jedno zapytanie zamiast trzech: `label_replace(...)` dokleja etykietę
`coord` (lat / lon / km/h), potem `labelsToFields` + `merge` składają jedną ramkę. Zapytanie
ma refId `/now/` (na głównej mapie `/trains/`). Filtr warstwy sprawdza, czy taki refId
istnieje, a potem dopasowuje ramki tym tekstem jako regexem, więc łapie też ramkę po merge
(`merge-/now/-/now/-...`). Ten sam układ na obu mapach.

## 30. Czy kwadraty są tam, gdzie naprawdę jest pociąg?

Sprawdzone 3.12.2026 dwoma skryptami (wyniki w README, sekcja *Are the train positions right?*):
- pozycja GPS vs odcinek rozkładu między ostatnim minionym a następnym punktem: 41/41 w
  promieniu 2,2 km (mediana 0,2 km);
- vs junat.net (inna mapa na żywo): 15/15 pozycji zgodnych z ich "next stop", opóźnienia 11/13
  w granicy minuty. Różnice to pociągi stojące na stacji: jedni liczą spóźniony przyjazd,
  drudzy odjazd o czasie.

GPS ma ok. 2/3 jadących pociągów pasażerskich. Pociągi podmiejskie na junat.net nie mają
numerów, więc tych nie dało się porównać.

Pomysł z InfluxDB (jak w "Projekt Poznan") rozważony i odrzucony: problem był w konfiguracji
geomapy, nie w Prometheusie. Prometheus trzyma tylko ostatnią pozycję jako wartość gauge'a
(etykiety: pociąg, kategoria, trace_id), więc liczba serii jest stała.

