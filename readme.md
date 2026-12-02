# ESP32 Wi-Fi CSI Motion Monitor (`Gnioki_BHM_repo`)

System wykrywania i wizualizacji ruchu w czasie rzeczywistym wykorzystujący analizę **CSI (Channel State Information)** oraz **RSSI** z mikrokontrolerów ESP32 podłączonych przez USB. Projekt składa się z backendu w Pythonie (Flask + przetwarzanie sygnałów NumPy) oraz interaktywnego dashboardu webowego.

## 🚀 Główne funkcjonalności

* **Wykrywania ruchu bez kamer (Wi-Fi Sensing):** Analiza wariancji znormalizowanych wektorów podnośnych CSI oraz spadków mocy sygnału RSSI.
* **Obsługa wielu odbiorników (Multi-RX & Fuzja danych):** Automatyczne wykrywanie podłączonych płytek ESP32 (`RX1`, `RX2`, ...), synchronizacja wspólnego nadajnika (`TX`) oraz potwierdzanie alarmów na podstawie korelacji między odbiornikami.
* **Zaawansowane przetwarzanie sygnału:**
  * Agregacja pakietów w przedziały czasowe (*Time Binning*, domyślnie 5 Hz / `0.2 s`).
  * Wygładzanie wykładnicze (EMA) amplitudy oraz wektorów CSI.
  * Automatyczna kalibracja poziomu tła (szumu) za pomocą mediany i MAD (*Median Absolute Deviation*) z wykrywaniem zaszumionego środowiska.
  * Diagnostyka odstających próbek w czasie rzeczywistym za pomocą strumieniowego filtru Hampela (`StreamingHampelFilter`).
* **Dashboard Webowy (UI):** Podgląd topologii urządzeń (TX $\rightarrow$ RX), wykresy sygnału na żywo (HTML5 Canvas), pasek postępu kalibracji, lista zdarzeń ruchu oraz możliwość ręcznej rekalibracji.
* **Logowanie do CSV:** Automatyczny zapis pomiarów i zdarzeń do pliku `motion_log.csv` z możliwością pobrania bezpośrednio z przeglądarki.

## 📁 Struktura projektu

* `detector.py` – główny skrypt serwera Flask, obsługa portów szeregowych (USB/UART), potok przetwarzania sygnałów CSI/RSSI, fuzja alarmów oraz zapis logów.
* `dashboard.html` – interfejs użytkownika (Dark Mode) komunikujący się z API backendu.
* `hampel_filter.py` – moduł strumieniowego filtru Hampela do diagnostyki trwałych zmian w sygnale CSI *(wymagany przez `detector.py`)*.
* `motion_log.csv` – automatycznie generowany log z odczytami (`timestamp`, `source_mac`, `rssi_dbm`, `csi_signal`, `motion_score`, `motion`, `receiver_id`).
* `measurements.csv` – archiwalne/referencyjne dane pomiarowe.

## 🛠️ Wymagania i instalacja

### 1. Wymagania sprzętowe
* Minimum 2–3 płytki **ESP32** (1 nadajnik **TX** oraz 1 lub więcej odbiorników **RX**).
* Przewody USB z obsługą transmisji danych.

### 2. Wymagania programowe
* Python 3.10+
* Biblioteki Pythona:
  ```bash
  pip install flask numpy pyserial
  ```

## 🔌 Wgrywanie firmware'u na ESP32

Aby system działał poprawnie, mikrokontrolery muszą pracować w architekturze **Nadajnik (TX) $\rightarrow$ Odbiorniki (RX)** z wykorzystaniem frameworka **ESP-IDF** (np. na bazie oficjalnego przykładu `esp-csi` od Espressif).

### 1. Przygotowanie nadajnika (`TX`)
1. Skonfiguruj i skompiluj projekt nadajnika (np. `csi_send` z repozytorium `esp-csi`) w środowisku **ESP-IDF**.
2. Ustaw stały kanał Wi-Fi (np. kanał `1` lub `6`) oraz odpowiednią częstotliwość wysyłania pakietów (zalecane min. `20–50 Hz`, aby zapełnić koszyki czasowe `0.2 s` w detektorze).
3. Podłącz płytkę TX przez USB i wgraj firmware:
   ```bash
   idf.py -p /dev/ttyUSB0 flash
   ```
   *(Na systemie Windows zastąp `/dev/ttyUSB0` odpowiednim portem, np. `COM3`).*
4. Po wgraniu nadajnik może być zasilany z dowolnego źródła USB (nie musi być podłączony do komputera z dashboardem). Zanotuj jego **adres MAC** (wyświetlany w monitorze portu szeregowego przy starcie).

### 2. Przygotowanie odbiorników (`RX1`, `RX2`, ...)
1. Skonfiguruj i skompiluj projekt odbiornika (np. `csi_recv` z `esp-csi`) na tym samym kanale Wi-Fi co nadajnik TX.
2. Upewnij się w `menuconfig` (`idf.py menuconfig`), że:
   * Włączona jest obsługa **Wi-Fi CSI** (`Component config -> Wi-Fi -> Wi-Fi CSI`).
   * Prędkość portu szeregowego UART jest ustawiona na **`115200` baud**.
   * Format wyjściowy linii odpowiada standardowi parsera w `detector.py`:
     ```text
     CSI_DATA,<seq>,<MAC_nadajnika>,<RSSI>,...,[<dane_podnosnych_I_Q>]
     ```
3. Podłącz kolejno płytki odbiorników RX i wgraj na każdą z nich firmware:
   ```bash
   idf.py -p /dev/ttyUSB1 flash
   ```
4. Zweryfikuj poprawność działania za pomocą monitora (`idf.py -p /dev/ttyUSB1 monitor`) — na ekranie powinny pojawiać się ciągłe linie zaczynające się od `CSI_DATA`. **Przed uruchomieniem `detector.py` zamknij monitor ESP-IDF**, aby zwolnić port COM/tty.

## ▶️ Uruchomienie

1. Podłącz zaprogramowane odbiorniki ESP32 (RX) do portów USB komputera.
2. Uruchom skrypt detektora:
   ```bash
   python detector.py
   ```
3. Otwórz przeglądarkę i przejdź pod adres:
   ```text
   http://localhost:8000
   ```
4. Po uruchomieniu system odczeka `3.0 s` (*startup delay*), a następnie przeprowadzi automatyczną kalibrację (minimum `40` próbek / `8.0 s` w warunkach bezruchu).

## ⚙️ Konfiguracja (Zmienne środowiskowe)

Zachowanie detektora można dostosować bez edycji kodu za pomocą zmiennych środowiskowych:

| Zmienna | Opis | Domyślna wartość |
| :--- | :--- | :--- |
| `CSI_SERIAL_PORTS` | Ręczna lista portów szeregowych oddzielona przecinkami (np. `COM3,COM4` lub `/dev/ttyUSB0,/dev/ttyUSB1`). | Automatyczne wykrywanie USB/UART |
| `CSI_SOURCE_MACS` | Lista dozwolonych adresów MAC nadajników TX (np. `1A:00:00:C5:1C:01`) lub `auto`. | Automatyczny wybór najsilniejszego wspólnego MAC |

Dodatkowe parametry detekcji (takie jak `MOTION_START_SCORE`, `RSSI_ALARM_DROP_DB`, `BASELINE_SAMPLES` czy `BIN_INTERVAL_SEC`) można skonfigurować bezpośrednio w stałych na początku pliku `detector.py`.

## 🌐 Endpointy API

Serwer HTTP (port `8000`) udostępnia następujące punkty końcowe:

* `GET /` – serwuje główny interfejs dashboardu (`dashboard.html`).
* `GET /status` – zwraca aktualny stan systemu w formacie JSON (status odbiorników, postęp kalibracji, stan alarmu fuzji: `QUIET`, `SUSPECTED`, `CONFIRMED`, `DEGRADED`, historia próbek i zdarzeń).
* `POST /calibrate` – wymusza ponowną kalibrację tła (przyjmuje opcjonalny parametr JSON `{"delay_s": 5.0}`).
* `POST /reset` – czyści historię wykresu oraz listę ostatnich zdarzeń w pamięci aplikacji.
* `GET /motion-log.csv` – pobiera pełny plik dziennika pomiarów `motion_log.csv`.