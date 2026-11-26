# Konfigurowanie relacji dwóch kontraktów

## Model

Jeden run ma dwie nogi `leg_a` i `leg_b`. Strategia nie zakłada, że są to kolejne
kontrakty godzinowe. W configu definiujesz relację:

```text
coefficient_a * mid(leg_a) + coefficient_b * mid(leg_b) = target_relation_value
```

Współczynniki muszą być niezerowe. Ceny obu nóg muszą używać porównywalnej
jednostki (`EUR/MWh`, `GBP/MWh` po uprzednim przeliczeniu itp.); silnik nie robi
automatycznej konwersji FX ani walutowej. `mwh_per_lot` służy do ekspozycji i
limitów, nie do konwersji ceny.

## 12:00 vs 12:30

```json
"pair": {
  "relation_name": "power_1230_minus_power_1200",
  "leg_a": "POWER_1200",
  "leg_b": "POWER_1230",
  "coefficient_a": "-1",
  "coefficient_b": "1",
  "target_relation_value": "-5.0"
}
```

To znaczy: `POWER_1230 - POWER_1200 = -5.0` w chwili wyjścia.

## UK vs Francja

```json
"pair": {
  "relation_name": "france_minus_uk",
  "leg_a": "GB_DAY_AHEAD_1200",
  "leg_b": "FR_DAY_AHEAD_1200",
  "coefficient_a": "-1",
  "coefficient_b": "1",
  "target_relation_value": "2.5"
},
"instruments": {
  "GB_DAY_AHEAD_1200": {
    "tick_size": "0.1",
    "mwh_per_lot": "1",
    "market": "GB",
    "price_unit": "EUR/MWh"
  },
  "FR_DAY_AHEAD_1200": {
    "tick_size": "0.1",
    "mwh_per_lot": "1",
    "market": "FR",
    "price_unit": "EUR/MWh"
  }
}
```

Jeśli surowa noga UK jest w `GBP/MWh`, trzeba najpierw dostarczyć serię
przeliczoną przez zdefiniowany, przyczynowy feed FX; nie wolno mieszać walut pod
tą samą etykietą `price_unit`.

## Pół godziny vs dwie godziny

```json
"pair": {
  "relation_name": "half_hour_minus_two_hour",
  "leg_a": "POWER_1200_1230",
  "leg_b": "POWER_1200_1400",
  "coefficient_a": "-1",
  "coefficient_b": "1",
  "target_relation_value": "1.2"
},
"instruments": {
  "POWER_1200_1230": {
    "tick_size": "0.1",
    "mwh_per_lot": "0.5",
    "delivery_start": "2026-01-15T12:00:00+01:00",
    "delivery_end": "2026-01-15T12:30:00+01:00"
  },
  "POWER_1200_1400": {
    "tick_size": "0.1",
    "mwh_per_lot": "2.0",
    "delivery_start": "2026-01-15T12:00:00+01:00",
    "delivery_end": "2026-01-15T14:00:00+01:00"
  }
}
```

Liczby `mwh_per_lot` są przykładowe: wpisz faktyczny mnożnik venue. Obecny
backtester market-makuje bezpośrednio obie nogi. Nie tworzy syntetycznego
dwugodzinnego koszyka z czterech kontraktów 30-minutowych — to byłby model 5 nóg
i wymaga kolejnej wersji risk managera oraz execution.
