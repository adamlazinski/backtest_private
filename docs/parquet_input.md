# Prywatne dane Parquet: wejście bez zmian w kodzie

## Zasada

CLI rozpoznaje format po rozszerzeniu: `.parquet` i `.pq` są czytane przez
`pyarrow`, a `.csv` przez standardowy loader CSV. Oba formaty przechodzą przez
ten sam walidator: timestamp musi mieć strefę/offset, ceny muszą być na siatce
ticka, książka nie może być crossed, a trade musi mieć znaną stronę agresora.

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
