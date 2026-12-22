"""# Issue #12 — sprzedaż energii i depozyt net-billing wg godzinowego RCE

Status: **w trakcie (Faza 0/1)** — gałąź `feature/issue-12-hourly-rce`.

## Cel

Umożliwić wycenę sprzedaży energii (eksportu) i depozytu net-billing wg
godzinowych cen RCE PSE (ceny 15-minutowe uśrednione do godziny) obok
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
   wycena `Σ export_h × RCE_h`, zaokrąglenie fakturowe, wykrywanie braków
   pokrycia; testy w `tests/test_hourly_rce.py`.
2. **Faza 1:** pobieranie i cache historycznych RCE (PSE API dzień po dniu,
   zapis do `market_price`), agregacja 15-min → godzina w
   `adapters/pse/rce_client.py`.
3. **Faza 2:** tryb wyceny depozytu w `verify_period` (opcja
   `monthly_rcem` domyślna / `hourly_rce`), fallback na RCEm z ostrzeżeniem
   przy brakującym pokryciu RCE; wyniki `sale_net_pln`,
   `deposit_generated_pln`, `weighted_rce_pln_kwh`.
4. **Faza 3:** sensory/atrybuty „sprzedaż wg RCE” obok RCEm, prognoza
   depozytu na żywo z dostępnych cen RCE i obsługa stawki tymczasowej /
   korekty.

## Otwarte pytanie

Potrzebny jest pełny przykład faktury produktu dynamicznego, gdzie sprzedaż
jest w pozycjach godzinowych/15-minutowych — dotychczasowa faktura w issue
#12 pokazuje miesięczny RCEm.
