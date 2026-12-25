# Issue #12 — sprzedaż energii i depozyt net-billing wg godzinowego RCE

Status: **Faza 0 scalona do `main` — NEW! (wersja testowa / eksperymentalna)**.
Kolejne fazy (integracja z `verify_period`, sensorami i cache RCE) pozostają w planie.

## Ustalenia z oficjalnych źródeł (research 2026-12-22)

- **PSE — raport RCE (publiczne API, bez klucza):**
  `https://api.raporty.pse.pl/api/rce-pln` zwraca **15-minutowe okresy
  rozliczania niezbilansowania (OREB)** — 96 rekordów na dobę (92/100 przy
  zmianie czasu). Ceny w obrębie godziny mogą się różnić (test API:
  np. 4 różne wartości w godzinie), więc nie wolno ich bezrefleksyjnie
  uśredniać, jeśli dostępne są dane energii 15-minutowe. Pola:
  `business_date`, `dtime`/`period`, `rce_pln` [zł/MWh],
  `dtime_utc`/`period_utc`, `publication_ts_utc`; filtr OData
  `$filter=business_date eq 'YYYY-MM-DD'`, stronicowanie przez `nextLink`.
  Dane od 14.06.2024 (po reformie rynku bilansującego); ceny publikowane
  w dniu poprzedzającym (zwykle po południu).
  Źródła: https://api.raporty.pse.pl/ ,
  https://www.pse.pl/oire/rce-rynkowa-cena-energii-elektrycznej ,
  https://raporty.pse.pl/report/rce-pln .
- **Energa Obrót — przewodnik po fakturze prosumenta net-billing:**
  „Wartość energii wprowadzonej do sieci” = **suma iloczynów wyznaczonych dla
  poszczególnych okresów 15 minut miesiąca: ilości energii wprowadzonej do
  sieci (z uwzględnieniem bilansowania godzinowego) oraz RCE**. Jeżeli RCE ma
  wartość ujemną, dla tego okresu przyjmuje się **0 zł/MWh**.
  Źródła: https://www.energa.pl/dom/obsluga/wszystko-o-fakturze/jak-czytac-fakture-prosumenta-net-billing-od-energi ,
  https://www.energa.pl/biznes/obsluga/szczegolowe-rozliczenie-do-faktury-dla-biznesu/biznes-szczegolowe-rozliczenie-do-faktury-prosumenta-net-billing-od-energi ,
  https://www.energa.pl/dom/strefa-prosumenta/net-billing .
- **Energa / gov.pl / URE:** od 1.07.2024 nowi prosumenci są rozliczani wg RCE
  (15-min ORN); starsi (do 30.06.2024) mogą zostać przy RCEm lub złożyć
  oświadczenie o przejściu na RCE. Depozyt jest powiększany o współczynnik
  **1,23** i przypisywany do konta w kolejnym miesiącu; niewykorzystany
  depozyt wygasa po 12 miesiącach, a zwrot nadpłaty wynosi do **30%** dla RCE
  (lub do 20% dla RCEm) — do sprawdzenia w modelu depozytu przy dalszych
  etapach.
  Źródła: https://www.gov.pl/web/klimat/korzystne-zmiany-dla-prosumentow ,
  https://www.gov.pl/web/klimat/prosument-pytania ,
  https://www.energa.pl/dom/strefa-prosumenta/net-billing .

**Wniosek techniczny:** reguła faktury jest 15-minutowa (`Σ_t export_t ×
max(0, RCE_t)`), a nie godzinowa. Nasza domena obsługuje już dowolne klucze
interwałowe (np. 15-minutowe epoch-seconds) i clamp ujemnego RCE do 0;
godzinowe uśrednianie RCE jest tylko przybliżeniem, gdy źródło energii ma
tylko rozdzielczość godzinową. Do pełnej zgodności potrzebne są 15-minutowe
dane energii wprowadzonej (ENERGA24 „Szczegółowe rozliczenie prosumenta”) —
do ustalenia w Fazie 1/2.

## Cel

Umożliwić wycenę sprzedaży energii (eksportu) i depozytu net-billing wg
godzinowych cen RCE PSE (ceny 15-minutowe uśredniane do godziny) obok
dotychczasowego miesięcznego RCEm, bez zmiany domyślnego zachowania faktur.

## Co wiadomo z danych

- Faktura z issue #12 (11.2026) ma stałą cenę poboru i **miesięczny RCEm
  0,58 zł/kWh** — nie jest to przykład rozliczenia godzinowego; domyślny
  tryb miesięczny musi pozostać bez zmian.
- Analiza 3 faktur + CSV 15-minutowych innego prosumenta pokazała depozyt
  wyceniany godzinowo; sumy „przed współczynnikiem” zgadzają się z lotami
  depozytu. Reguła zaokrągleń z faktur: najpierw netto sprzedaży do grosza,
  potem ×1,23 i ponownie do grosza (`65,295075 → 65,30 → 80,32`).
- Integracja już pobiera 15-minutowe/godzinowe RCE z PSE (sensory RCE,
  arbitraż, zapis w `market_price`), ale tylko bieżący/dni następny.

## Plan

1. **Faza 0 (gotowe wstępnie):** czysta domena
   `core/settlement/hourly_rce.py`: godzinowe salda ujemne per strefa,
   wycena `Σ export_t × RCE_t` (klucze dowolnych interwałów, clamp ujemnego
   RCE do 0), zaokrąglenie fakturowe, wykrywanie braków pokrycia; testy w
   `tests/test_hourly_rce.py`.
2. **Faza 1:** pobieranie i cache historycznych RCE z PSE API (`rce-pln`)
   dzień po dniu (albo zakresem z `nextLink`), zapis do `market_price`,
   pokrycie 15-minutowe/OREB, agregacja tylko jako fallback dla danych
   godzinowych; ustalić dostępność 15-minutowych danych energii z Energa.
3. **Faza 2:** tryb wyceny depozytu w `verify_period` (opcja
   `monthly_rcem` domyślna / `hourly_rce`/`rce_15m`), fallback na RCEm z
   ostrzeżeniem przy brakującym pokryciu RCE; wyniki `sale_net_pln`,
   `deposit_generated_pln`, `weighted_rce_pln_kwh`.
4. **Faza 3:** sensory/atrybuty „sprzedaż wg RCE” obok RCEm, prognoza
   depozytu na żywo z dostępnych cen RCE, obsługa stawki tymczasowej /
   korekty oraz weryfikacja limitu zwrotu (30% RCE / 20% RCEm).

## Otwarte pytanie

Potrzebny jest pełny przykład faktury produktu dynamicznego, gdzie sprzedaż
jest w pozycjach godzinowych/15-minutowych — dotychczasowa faktura w issue
#12 pokazuje miesięczny RCEm. Dodatkowo: czy ENERGA24 udostępnia 15-minutowe
dane energii (poza raportem szczegółowym) do automatycznego pobrania?
