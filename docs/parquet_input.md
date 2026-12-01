# Prywatne dane Parquet: wejście bez zmian w kodzie

## Zasada

CLI rozpoznaje format po rozszerzeniu: `.parquet` i `.pq` są czytane przez
`pyarrow`, a `.csv` przez standardowy loader CSV. Oba formaty przechodzą przez
ten sam walidator: timestamp musi mieć strefę/offset, ceny muszą być na siatce
ticka, książka nie może być crossed, a trade musi mieć znaną stronę agresora.

Jeżeli Parquet powstał przez `DataFrame.to_parquet()` i czas jest
`DatetimeIndex`, nie trzeba robić z niego zwykłej kolumny. Ustaw w mapowaniu
`"timestamp": "__index__"`. Reader odczyta fizyczną kolumnę indeksu z metadanych
pandas (zwykle `__index_level_0__`). Gdy w mappingu zostawisz `"timestamp"`, a
literalnej kolumny o tej nazwie nie ma, ten sam pandasowy indeks jest wykrywany
automatycznie.

Wymagany jest Python 3.11+ oraz zależność runtime `pyarrow` instalowana wraz z
projektem:

```bash
python3 -m pip install -e .
```

Nie zapisuj plików dostawcy w `examples/`. Umieść je np. pod `data/`, które Git
ignoruje, i wskaż ścieżki jawnie w komendzie.

## Kanoniczny model

Quotes są pełnymi snapshotami L1 i potrzebują logicznych pól:

```text
timestamp, contract_id, bid_price, bid_size, ask_price, ask_size
```

Trades potrzebują:

```text
timestamp, contract_id, price, size, aggressor_side
```

Opcjonalne pola obu plików to `sequence`; opcjonalne `trade_id` w trades musi
być globalnie unikalne. Timestamp w Parquet musi być `timestamp` z timezone albo
tekstem ISO-8601 z offsetem. Naiwny `datetime64` jest celowo odrzucany, ponieważ
nie da się bezpiecznie ustalić CET/CEST.

Numeryczne kolumny mogą być Parquet `decimal`, `int`, `float` albo stringiem
dziesiętnym. Do silnika trafiają jako `Decimal`; `NaN`, infinity, null i ceny
poza tickiem przerywają run z numerem wiersza. Dla maksymalnej powtarzalności
preferuj `decimal` albo tekst dziesiętny zamiast `float`.

## Mapowanie nazw dostawcy

Nie trzeba zmieniać kodu, jeżeli feed używa innych nazw. Wstaw sekcję `data` do
configu. Lewa strona jest zawsze nazwą kanoniczną, prawa — dokładną nazwą kolumny
w Twoim Parquet lub CSV.

```json
"data": {
  "quote_columns": {
    "timestamp": "event_time",
    "contract_id": "instrument",
    "bid_price": "best_bid",
    "bid_size": "best_bid_size",
    "ask_price": "best_ask",
    "ask_size": "best_ask_size"
  },
  "trade_columns": {
    "timestamp": "event_time",
    "contract_id": "instrument",
    "price": "trade_price",
    "size": "trade_size",
    "aggressor_side": "side"
  }
}
```

Mapa ma zawierać dokładnie wszystkie pola kanoniczne i każda wskazana kolumna
źródłowa musi istnieć. Pomyłka w nazwie nie prowadzi do cichego pustego runu —
loader zakończy się czytelnym błędem przed uruchomieniem backtestu.

## Horyzontalny order book z kilkoma poziomami

Najwygodniejszy układ wejścia to **jeden wiersz na `(timestamp, contract_id)`**.
Poziomy książki mogą pozostać horyzontalnie w tym samym pliku, na przykład:

```text
event_time, instrument,
bid_px_1, bid_qty_1, ask_px_1, ask_qty_1,
bid_px_2, bid_qty_2, ask_px_2, ask_qty_2,
...,
bid_px_5, bid_qty_5, ask_px_5, ask_qty_5
```

W obecnym MVP model sygnału, kolejka i wymuszone wyjście są celowo modelem
**L1**. W konfiguracji wskaż więc kolumny pierwszego poziomu:

```json
"data": {
  "quote_columns": {
    "timestamp": "event_time",
    "contract_id": "instrument",
    "bid_price": "bid_px_1",
    "bid_size": "bid_qty_1",
    "ask_price": "ask_px_1",
    "ask_size": "ask_qty_1"
  },
  "trade_columns": {
    "timestamp": "event_time",
    "contract_id": "instrument",
    "price": "trade_px",
    "size": "trade_qty",
    "aggressor_side": "aggressor_side"
  }
}
```

Kolumny `_2`–`_5` są bezpiecznie pomijane przez reader (nie są nawet ładowane
do pamięci). Nie oznacza to, że są wykorzystane w symulacji: nie ma jeszcze
modelu kolejki L2 ani sweepu po głębokości. Dzięki temu wynik nie przypisuje
sobie fikcyjnej precyzji. Zachowaj te kolumny w źródłowym Parquet — staną się
wejściem do późniejszego modelu L2, bez zmiany archiwum danych.

Każdy wiersz musi zawierać poprawny, nie-crossed top of book:
`bid_px_1 < ask_px_1`, nieujemne rozmiary i cenę zgodną z tickiem instrumentu.
Wiersze uporządkuj rosnąco po `event_time`; gdy dwa zdarzenia tego samego
kontraktu mają ten sam czas, dodaj rosnące `sequence`. Timestamp musi mieć
strefę/offset, np. `2026-01-15T11:00:00.123+01:00` albo być typem Parquet
`timestamp` z timezone.

Jeśli dostawca zapisuje oba kontrakty jako osobne zestawy kolumn w **jednym
szerokim wierszu** (np. `POWER_1200_bid_px_1` oraz `POWER_1230_bid_px_1`),
najpierw znormalizuj go do powyższej postaci long: dwa wiersze z odpowiednim
`contract_id`. Obecny loader nie zgaduje identyfikatora kontraktu z nazw
kolumn, aby nie pomylić nóg relacji.

Do `fill_model: "trade_queue"` potrzebny jest także plik trades z kierunkiem
agresora: `SELL` może wypełnić nasz bid, a `BUY` nasz ask. Sam order book L1
nie wystarcza do uczciwego odtworzenia kolejki. Gdy nie masz trade’ów, można
uruchomić scenariusz `quote_through`, ale należy go traktować jako mniej
wiarygodny sensitivity test, a nie wynik bazowy.

## Jeden Parquet z całym dniem i wszystkimi delivery

Polecenie `coupled-mm-day` wykrywa wszystkie różne wartości `delivery_start` w
Parquet orderbooków. Domyślnie tworzy niezależny run dla każdej pary o
kolejnych startach oddalonych dokładnie o 30 minut: `12:00–12:30`,
`12:30–13:00` itd. Każdy run ma własne pozycje i PnL — nie miesza ekspozycji
między parami.

W pliku quotes wymagane są: pandasowy indeks czasu (lub zwykła kolumna czasu),
`delivery_start`, oraz kolumny L1. W pliku trades muszą być: ten sam rodzaj
timestampu, `delivery_start`, cena, rozmiar i strona agresora. `delivery_start`
powinien mieć ISO-8601 z offsetem; przy wartości bez offsetu interpretujemy go
jako czas z `session.timezone` w configu.

Config pozostaje szablonem parametrów: tick, lot, MWh, limity, target relacji,
opłaty i latency są kopiowane do każdego wykrytego delivery. Wstaw przy tym
mapping indeksu i rzeczywistych nazw L1, np.:

```json
"data": {
  "quote_columns": {
    "timestamp": "__index__",
    "contract_id": "delivery_start",
    "bid_price": "bid_px_1",
    "bid_size": "bid_qty_1",
    "ask_price": "ask_px_1",
    "ask_size": "ask_qty_1"
  },
  "trade_columns": {
    "timestamp": "__index__",
    "contract_id": "delivery_start",
    "price": "trade_price",
    "size": "trade_qty",
    "aggressor_side": "aggressor_side"
  }
}
```

Uruchomienie całego pliku dnia:

```bash
PYTHONPATH=src python3 -m coupled_mm.day_runner \
  --config configs/private_provider.json \
  --quotes data/orderbooks_2026-01-15.parquet \
  --trades data/trades_2026-01-15.parquet \
  --output-dir outputs/2026-01-15
```

Domyślny czas sesji każdej pary to od 3 godzin przed `delivery_start` pierwszej
(wcześniejszej) nogi do 15 minut przed nim. W tym całym oknie strategia market
make’uje obie nogi względem siebie; wyjście i anulowanie quote’ów odnoszą się
zawsze do wcześniejszego delivery w parze. Zmień czas startu jawnie przez
`--quote-lead-minutes` i
`--exit-lead-minutes`; długość pary zmienia `--pair-interval-minutes`.
`day_summary.json` w katalogu wyjściowym zawiera status każdej pary, a pełne
raporty znajdują się pod `pairs/<delivery_A>__<delivery_B>/`.

## Uruchomienie

```bash
PYTHONPATH=src python3 -m coupled_mm.cli \
  --config configs/private_provider.json \
  --quotes data/orderbooks_2026-01-15.parquet \
  --trades data/trades_2026-01-15.parquet \
  --output-dir outputs/2026-01-15
```

`manifest.json` zapisuje hash SHA-256, rozmiar, format oraz zastosowane mapowanie
kolumn, ale nie kopiuje prywatnych wierszy. `analysis.json` zawiera zwięzłe
podsumowanie relacji, filli i statusu wyjścia.

## Granica obecnej wersji

Parquet jest czytany batchami, ale replay pierwszej wersji nadal trzyma zdarzenia
po walidacji w pamięci. To jest właściwe dla pojedynczych sesji i prototypowania.
Przed uruchomieniem wielu miesięcy ticków należy dodać streamingowy merge i
partycjonowanie po dacie; obecny silnik nie powinien udawać systemu big-data.
