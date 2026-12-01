    import csv
    import glob
    import os
    import re
    import threading
    import time
    from collections import deque
    from datetime import datetime

    import numpy as np
    import serial
    from flask import Flask, jsonify, send_file, send_from_directory

    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    SERIAL_PORT = "/dev/cu.usbserial-0001"
    SERIAL_BAUDRATE = 115200
    # Set to an empty string to choose the most frequent source automatically.
    PREFERRED_SOURCE_MAC = "1A:00:00:C5:1C:01"
    CSV_LOG_PATH = os.path.join(BASE_DIR, "motion_log.csv")
    CSI_SKIP_PREFIX_BYTES = 4
    CSI_DEBUG = False
    CSV_HEADER = [
        "timestamp",
        "source_mac",
        "rssi_dbm",
        "csi_signal",
        "motion_score",
        "motion",
        "receiver_id",
    ]
    LEGACY_CSV_HEADER = CSV_HEADER[:-1]

    BASELINE_SAMPLES = 25
    WINDOW_SIZE = 15
    SMOOTH_ALPHA = 0.4
    MOTION_START_SCORE = 2.5
    MOTION_STOP_SCORE = 1.4
    START_CONFIRM_SAMPLES = 3
    STOP_CONFIRM_SAMPLES = 4
    SOURCE_DISCOVERY_SAMPLES = 30
    SOURCE_TIMEOUT_SEC = 15.0
    SOURCE_RESELECT_SAMPLES = 2
    DATA_STALE_SEC = 15.0
    MAX_HISTORY = 240
    MAX_EVENTS = 40

    state_lock = threading.Lock()
    log_lock = threading.Lock()
    source_lock = threading.Lock()
    running = True
    receiver_states = {}
    reader_threads = {}
    motion_events = deque(maxlen=MAX_EVENTS)
    shared_source_mac = None


    def new_receiver_state(port: str, receiver_id: str):
        return {
            "receiver_id": receiver_id,
            "port": port,
            "port_open": False,
            "connected": False,
            "data_fresh": False,
            "calibrating": True,
            "calibration_progress": 0,
            "sample_timestamp": None,
            "sample_count": 0,
            "source_mac": None,
            "rssi": None,
            "signal": None,
            "baseline_signal": None,
            "score": 0.0,
            "motion": False,
            "motion_duration_s": 0.0,
            "history": deque(maxlen=MAX_HISTORY),
        }


    def discover_serial_ports():
        ports = sorted(glob.glob("/dev/cu.usbserial-*"))
        if SERIAL_PORT in ports:
            ports.remove(SERIAL_PORT)
            ports.insert(0, SERIAL_PORT)
        return ports or [SERIAL_PORT]


    def parse_csi_line(line: str):
        if not line or "CSI_DATA" not in line:
            return None
        match = re.search(r"\[([^\[\]]+)\]", line)
        if not match:
            return None
        parts = match.group(1).replace(",", " ").split()
        if len(parts) < 4:
            return None
        try:
            values = np.array([float(part) for part in parts], dtype=np.float64)
        except ValueError:
            return None
        if not np.all(np.isfinite(values)):
            return None
        values = values[CSI_SKIP_PREFIX_BYTES:]
        if len(values) < 2 or len(values) % 2:
            return None

        subcarriers = values.reshape(-1, 2)
        subcarriers = subcarriers[np.any(subcarriers != 0, axis=1)]
        if len(subcarriers) == 0:
            return None

        imaginary = subcarriers[:, 0]
        real = subcarriers[:, 1]
        return float(np.mean(np.hypot(real, imaginary)))


    def parse_csi_record(line: str):
        fields = line.split(",", 3)
        if len(fields) < 4 or fields[0] != "CSI_DATA":
            return None
        try:
            rssi = int(fields[3].split(",", 1)[0])
        except ValueError:
            return None
        signal = parse_csi_line(line)
        if signal is None:
            return None
        return fields[2], rssi, signal


    def select_csi_source(records):
        grouped = {}
        for mac, rssi, signal in records:
            grouped.setdefault(mac, []).append((rssi, signal))
        if not grouped:
            return None
        return max(
            grouped.items(),
            key=lambda item: (
                len(item[1]),
                float(np.median([sample[0] for sample in item[1]])),
            ),
        )[0]


    def set_port_open(port: str, is_open: bool):
        with state_lock:
            state = receiver_states.get(port)
            if state is not None:
                state["port_open"] = is_open


    def get_shared_source():
        with source_lock:
            return shared_source_mac


    def publish_shared_source(receiver_id: str, source_mac: str):
        global shared_source_mac
        if source_mac is None:
            return
        with source_lock:
            if receiver_id == "RX1" or shared_source_mac is None:
                shared_source_mac = source_mac


    def serial_sample_generator(serial_port: str, receiver_id: str):
        while running:
            try:
                with serial.Serial(
                    serial_port, baudrate=SERIAL_BAUDRATE, timeout=1.0
                ) as ser:
                    set_port_open(serial_port, True)
                    print(f"[SERIAL] Połączono z {serial_port} @ {SERIAL_BAUDRATE}")

                    discovery = []
                    while running and len(discovery) < SOURCE_DISCOVERY_SAMPLES:
                        raw = ser.readline()
                        if not raw:
                            continue
                        line = raw.decode("utf-8", errors="ignore").replace("\x00", "").strip()
                        record = parse_csi_record(line)
                        if record is not None:
                            discovery.append(record)

                    local_source = select_csi_source(discovery)
                    shared_source = get_shared_source()
                    target_mac = (
                        PREFERRED_SOURCE_MAC
                        or (
                            local_source
                            if receiver_id == "RX1"
                            else shared_source or local_source
                        )
                    )
                    publish_shared_source(receiver_id, target_mac)
                    pending = deque(
                        record for record in discovery if record[0] == target_mac
                    )
                    last_target_sample = time.monotonic()
                    alternate_samples = []
                    print(f"[CSI] {serial_port}: wybrano nadajnik {target_mac}")

                    while running:
                        shared_source = get_shared_source()
                        if (
                            receiver_id != "RX1"
                            and shared_source is not None
                            and shared_source != target_mac
                        ):
                            target_mac = shared_source
                            pending.clear()
                            alternate_samples.clear()
                            last_target_sample = time.monotonic()
                            print(
                                f"[CSI] {serial_port}: synchronizacja nadajnika "
                                f"{target_mac}"
                            )

                        if pending:
                            yield pending.popleft()
                            continue

                        raw = ser.readline()
                        if not raw:
                            continue
                        line = raw.decode("utf-8", errors="ignore").replace("\x00", "").strip()
                        record = parse_csi_record(line)
                        if record is None:
                            continue

                        now = time.monotonic()
                        if record[0] == target_mac:
                            last_target_sample = now
                            alternate_samples.clear()
                            yield record
                        elif (
                            not PREFERRED_SOURCE_MAC
                            and now - last_target_sample >= SOURCE_TIMEOUT_SEC
                        ):
                            alternate_samples.append(record)
                            if len(alternate_samples) >= SOURCE_RESELECT_SAMPLES:
                                new_target = select_csi_source(alternate_samples)
                                if new_target != target_mac:
                                    target_mac = new_target
                                    publish_shared_source(receiver_id, target_mac)
                                    last_target_sample = now
                                    pending = deque(
                                        item
                                        for item in alternate_samples
                                        if item[0] == target_mac
                                    )
                                    print(
                                        f"[CSI] {serial_port}: zmiana nadajnika na "
                                        f"{target_mac}"
                                    )
                                alternate_samples.clear()
            except serial.SerialException as exc:
                print(f"[SERIAL] {serial_port}: {exc}. Ponawiam za 1.5 s.")
                time.sleep(1.5)
            finally:
                set_port_open(serial_port, False)


    def prepare_csv_log():
        if not os.path.exists(CSV_LOG_PATH) or os.path.getsize(CSV_LOG_PATH) == 0:
            with open(CSV_LOG_PATH, "w", newline="", encoding="utf-8") as log_file:
                csv.writer(log_file).writerow(CSV_HEADER)
            return

        with open(CSV_LOG_PATH, newline="", encoding="utf-8") as log_file:
            reader = csv.reader(log_file)
            header = next(reader, None)

        if header == CSV_HEADER:
            return
        if header != LEGACY_CSV_HEADER:
            raise ValueError(f"Nieznany format pliku CSV: {CSV_LOG_PATH}")

        temp_path = CSV_LOG_PATH + ".tmp"
        try:
            with open(CSV_LOG_PATH, newline="", encoding="utf-8") as source:
                reader = csv.reader(source)
                next(reader, None)
                with open(temp_path, "w", newline="", encoding="utf-8") as target:
                    writer = csv.writer(target)
                    writer.writerow(CSV_HEADER)
                    for line_number, row in enumerate(reader, start=2):
                        if len(row) != len(LEGACY_CSV_HEADER):
                            raise ValueError(
                                f"Nieprawidłowy wiersz {line_number} w {CSV_LOG_PATH}"
                            )
                        writer.writerow(row + ["RX1"])
            os.replace(temp_path, CSV_LOG_PATH)
        except Exception:
            if os.path.exists(temp_path):
                os.remove(temp_path)
            raise


    app = Flask(__name__)


    @app.route("/")
    def dashboard():
        return send_from_directory(BASE_DIR, "dashboard.html")


    @app.route("/status")
    def get_status():
        with state_lock:
            receivers = []
            for state in sorted(
                receiver_states.values(),
                key=lambda item: int(item["receiver_id"][2:]),
            ):
                payload = dict(state)
                payload["history"] = list(state["history"])
                sample_timestamp = payload["sample_timestamp"]
                payload["data_fresh"] = (
                    sample_timestamp is not None
                    and time.time() - sample_timestamp <= DATA_STALE_SEC
                )
                payload["connected"] = payload["port_open"] and payload["data_fresh"]
                receivers.append(payload)

            events = [
                {key: value for key, value in event.items() if not key.startswith("_")}
                for event in motion_events
            ]

        primary = max(
            receivers,
            key=lambda item: item["sample_timestamp"] or 0,
            default=new_receiver_state(SERIAL_PORT, "RX1"),
        )
        connected_receivers = [receiver for receiver in receivers if receiver["connected"]]
        latest_timestamp = max(
            (receiver["sample_timestamp"] for receiver in receivers if receiver["sample_timestamp"]),
            default=None,
        )
        response = dict(primary)
        response["history"] = list(primary["history"])
        response.update({
            "receivers": receivers,
            "events": events,
            "connected": bool(connected_receivers),
            "data_fresh": any(receiver["data_fresh"] for receiver in receivers),
            "port_open": any(receiver["port_open"] for receiver in receivers),
            "motion": any(receiver["motion"] for receiver in connected_receivers),
            "motion_duration_s": max(
                (
                    receiver["motion_duration_s"]
                    for receiver in connected_receivers
                    if receiver["motion"]
                ),
                default=0.0,
            ),
            "sample_count": sum(receiver["sample_count"] for receiver in receivers),
            "sample_timestamp": latest_timestamp,
        })
        return jsonify(response)


    @app.route("/reset", methods=["POST"])
    def reset_history():
        with state_lock:
            for state in receiver_states.values():
                state["history"].clear()
            motion_events.clear()
        return jsonify({"ok": True})


    @app.route("/motion-log.csv")
    def download_log():
        if not os.path.exists(CSV_LOG_PATH):
            return jsonify({"error": "Log nie jest jeszcze dostępny."}), 404
        return send_file(CSV_LOG_PATH, as_attachment=True, download_name="motion_log.csv")


    def run_http_server():
        app.run(host="0.0.0.0", port=8000, debug=False, use_reloader=False)


    def detection_loop(serial_port: str, receiver_id: str):
        log_exists = os.path.exists(CSV_LOG_PATH) and os.path.getsize(CSV_LOG_PATH) > 0
        baseline_values = []
        signal_window = deque(maxlen=WINDOW_SIZE)
        smoothed_signal = None
        baseline_mean = None
        baseline_std = 0.05
        calibrating = True
        active_source_mac = None
        motion_active = False
        active_event = None
        high_score_samples = 0
        quiet_samples = 0
        sample_count = 0
        last_debug_timestamp = 0.0

        with open(CSV_LOG_PATH, "a", newline="", encoding="utf-8") as log_file:
            writer = csv.writer(log_file)
            if not log_exists:
                with log_lock:
                    writer.writerow(CSV_HEADER)
                    log_file.flush()

            print(
                f"[START] {receiver_id} ({serial_port}) — kalibracja "
                f"{BASELINE_SAMPLES} próbek"
            )

            for source_mac, rssi, signal in serial_sample_generator(
                serial_port, receiver_id
            ):
                if source_mac != active_source_mac:
                    if active_event is not None:
                        with state_lock:
                            active_event.update({
                                "ended_at": datetime.now().isoformat(timespec="seconds"),
                                "duration_s": round(
                                    time.time() - active_event["_started_ts"], 2
                                ),
                                "active": False,
                            })
                    active_source_mac = source_mac
                    baseline_values = []
                    signal_window.clear()
                    smoothed_signal = None
                    baseline_mean = None
                    baseline_std = 0.05
                    calibrating = True
                    motion_active = False
                    active_event = None
                    high_score_samples = 0
                    quiet_samples = 0
                    print(f"[CSI] {receiver_id}: kalibracja dla {source_mac}")

                sample_timestamp = time.time()
                sample_time = datetime.fromtimestamp(sample_timestamp).isoformat(
                    timespec="seconds"
                )
                sample_count += 1
                smoothed_signal = (
                    signal
                    if smoothed_signal is None
                    else SMOOTH_ALPHA * signal + (1.0 - SMOOTH_ALPHA) * smoothed_signal
                )

                score = 0.0
                if calibrating:
                    baseline_values.append(smoothed_signal)
                    if len(baseline_values) >= BASELINE_SAMPLES:
                        baseline_mean = float(np.mean(baseline_values))
                        baseline_std = max(float(np.std(baseline_values)), 0.05)
                        calibrating = False
                        print(
                            f"[CSI] {receiver_id}: kalibracja zakończona; "
                            f"sigma={baseline_std:.3f}"
                        )
                else:
                    signal_window.append(smoothed_signal)
                    if len(signal_window) >= 5:
                        score = float(np.std(signal_window)) / baseline_std

                    if not motion_active:
                        high_score_samples = (
                            high_score_samples + 1
                            if score >= MOTION_START_SCORE
                            else 0
                        )
                        if high_score_samples >= START_CONFIRM_SAMPLES:
                            motion_active = True
                            quiet_samples = 0
                            active_event = {
                                "_started_ts": sample_timestamp,
                                "started_at": sample_time,
                                "ended_at": None,
                                "duration_s": 0.0,
                                "peak_score": round(score, 2),
                                "source_mac": source_mac,
                                "receiver_id": receiver_id,
                                "active": True,
                            }
                            high_score_samples = 0
                            with state_lock:
                                motion_events.appendleft(active_event)
                    else:
                        with state_lock:
                            active_event["peak_score"] = round(
                                max(active_event["peak_score"], score), 2
                            )
                            active_event["duration_s"] = round(
                                sample_timestamp - active_event["_started_ts"], 2
                            )
                        quiet_samples = (
                            quiet_samples + 1 if score <= MOTION_STOP_SCORE else 0
                        )
                        if quiet_samples >= STOP_CONFIRM_SAMPLES:
                            with state_lock:
                                active_event["ended_at"] = sample_time
                                active_event["active"] = False
                            motion_active = False
                            active_event = None
                            quiet_samples = 0

                if CSI_DEBUG and sample_timestamp - last_debug_timestamp >= 1.0:
                    print(
                        f"[CSI] {receiver_id} raw_amp={signal:.2f} "
                        f"filtered_amp={smoothed_signal:.2f} "
                        f"score={score:.2f}/{MOTION_START_SCORE:.2f} "
                        f"motion={motion_active}"
                    )
                    last_debug_timestamp = sample_timestamp

                point = {
                    "timestamp": sample_timestamp,
                    "signal": round(smoothed_signal, 3),
                    "score": round(score, 2),
                    "motion": motion_active,
                }
                with log_lock:
                    writer.writerow([
                        sample_time,
                        source_mac,
                        rssi,
                        point["signal"],
                        point["score"],
                        motion_active,
                        receiver_id,
                    ])
                    log_file.flush()

                with state_lock:
                    state = receiver_states[serial_port]
                    state["history"].append(point)
                    state.update({
                        "sample_timestamp": sample_timestamp,
                        "sample_count": sample_count,
                        "source_mac": source_mac,
                        "rssi": rssi,
                        "signal": point["signal"],
                        "baseline_signal": (
                            round(baseline_mean, 3) if baseline_mean is not None else None
                        ),
                        "score": point["score"],
                        "motion": motion_active,
                        "motion_duration_s": (
                            round(sample_timestamp - active_event["_started_ts"], 2)
                            if active_event is not None
                            else 0.0
                        ),
                        "calibrating": calibrating,
                        "calibration_progress": min(
                            len(baseline_values), BASELINE_SAMPLES
                        ),
                    })


    def start_receiver(serial_port: str):
        with state_lock:
            if serial_port in reader_threads:
                return
            receiver_id = f"RX{len(receiver_states) + 1}"
            receiver_states[serial_port] = new_receiver_state(serial_port, receiver_id)
            thread = threading.Thread(
                target=detection_loop,
                args=(serial_port, receiver_id),
                daemon=True,
                name=f"csi-{receiver_id}",
            )
            reader_threads[serial_port] = thread
        thread.start()


    def monitor_serial_ports():
        while running:
            for serial_port in discover_serial_ports():
                start_receiver(serial_port)
            time.sleep(2.0)


    def main():
        global running
        running = True
        prepare_csv_log()
        for serial_port in discover_serial_ports():
            start_receiver(serial_port)
        threading.Thread(target=monitor_serial_ports, daemon=True).start()
        threading.Thread(target=run_http_server, daemon=True).start()
        try:
            while running:
                time.sleep(1.0)
        except KeyboardInterrupt:
            running = False
            print("\n[STOP] Zatrzymano detektor.")


    if __name__ == "__main__":
        main()
