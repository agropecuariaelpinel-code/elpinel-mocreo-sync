import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

API_BASE = "https://api.mocreo.com/v1/public/devices"
DEFAULT_DEVICE_IDS = ["MC28372FAEBBD4"]  # Nevera Vacuna (NS1)
TEMP_MIN = float(os.environ.get("TEMP_MIN") or "2.0")
TEMP_MAX = float(os.environ.get("TEMP_MAX") or "8.0")


def get_env_required(name):
    val = (os.environ.get(name) or "").strip()
    if not val:
        raise ValueError(f"Falta la variable de entorno secreta: {name}")
    return val


def fetch_mocreo_device(device_id, api_key):
    url = f"{API_BASE}/{device_id}"
    req = urllib.request.Request(
        url,
        headers={
            "X-API-Key": api_key,
            "Accept": "application/json",
            "User-Agent": "ElPinel-CloudSync/1.0",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    if not data.get("success") or not data.get("result"):
        raise RuntimeError(f"Respuesta inesperada de MOCREO para {device_id}")
    return data["result"]


def parse_reading(res):
    dev_id = res.get("id") or "UNKNOWN"
    attrs = res.get("attributes") or {}
    labels = attrs.get("labels") or {}
    name = (labels.get("displayName") or res.get("name") or dev_id).strip()

    props = res.get("properties") or {}
    raw_temp = props.get("temperature")
    if raw_temp is None:
        raise ValueError(f"El dispositivo {dev_id} no reporto campo 'temperature'.")

    cfg_obj = attrs.get("config") or res.get("config") or {}
    cal = (cfg_obj.get("calibration") or {}).get("temperature") or {}
    offset = float(cal.get("value") or 0.0)
    temp_c = round((float(raw_temp) / 100.0) + offset, 2)

    online = bool(attrs.get("online") if "online" in attrs else res.get("online"))
    rssi = (props.get("network") or {}).get("rssi")

    now_dt = datetime.now(timezone.utc)
    bucket_10m = int(now_dt.timestamp()) // 600
    slot_dt = datetime.fromtimestamp(bucket_10m * 600, tz=timezone.utc)
    rec_id = f"mocreo_{dev_id}_{bucket_10m}"

    status_txt = "En linea" if online else "SIN CONEXION"
    rssi_txt = f" • Wi-Fi {rssi} dBm" if rssi is not None else ""
    cal_txt = f" • Cal {offset:+.1f}°C" if offset else ""

    row = {
        "id": rec_id,
        "equipo": name,
        "temperatura": temp_c,
        "responsable": "Sensor MOCREO NS1",
        "fecha_hora": slot_dt.isoformat(),
        "notas": f"Auto 24/7 ({status_txt}{rssi_txt}{cal_txt})",
    }
    return row, online


def send_ntfy_alert(topic, title, message, priority="5", tags="rotating_light,thermometer"):
    if not topic:
        return
    url = f"https://ntfy.sh/{topic}"
    req = urllib.request.Request(
        url,
        data=message.encode("utf-8"),
        headers={
            "Title": title.replace("°", "").encode("ascii", "ignore").decode("ascii"),
            "Priority": str(priority),
            "Tags": tags,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            _ = resp.read()
        print(f"ALERTA ntfy enviada -> {title}")
    except Exception as e:
        print(f"ERROR enviando alerta ntfy: {e}")


def upsert_cold_chain(rows, sb_url, sb_key):
    url = sb_url.rstrip("/") + "/rest/v1/cadena_frio?on_conflict=id"
    headers = {
        "apikey": sb_key,
        "Authorization": f"Bearer {sb_key}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(rows).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            _ = resp.read()
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"HTTP {e.code}: {body}")


def main():
    api_key = get_env_required("MOCREO_API_KEY")
    sb_url = get_env_required("SUPABASE_URL")
    sb_key = get_env_required("SUPABASE_KEY")
    ntfy_topic = (os.environ.get("NTFY_TOPIC") or "").strip()

    raw_ids = (os.environ.get("MOCREO_DEVICE_IDS") or "").strip()
    device_ids = [d.strip() for d in raw_ids.split(",") if d.strip()] or DEFAULT_DEVICE_IDS

    rows = []
    for dev_id in device_ids:
        res = fetch_mocreo_device(dev_id, api_key)
        row, online = parse_reading(res)
        rows.append(row)
        print(f"Lectura: {row['equipo']} -> {row['temperatura']:.2f} °C | {row['fecha_hora']} | {row['notas']}")

        if not online:
            send_ntfy_alert(
                ntfy_topic,
                f"Sin conexion: {row['equipo']}",
                f"El sensor {row['equipo']} aparece SIN CONEXION. Ultima temperatura registrada: {row['temperatura']:.2f} °C.",
                priority="4",
                tags="warning,electric_plug",
            )
        elif row["temperatura"] < TEMP_MIN or row["temperatura"] > TEMP_MAX:
            estado = "ALTA" if row["temperatura"] > TEMP_MAX else "BAJA"
            send_ntfy_alert(
                ntfy_topic,
                f"ALERTA {estado}: {row['equipo']} ({row['temperatura']:.2f} °C)",
                f"La nevera {row['equipo']} esta en {row['temperatura']:.2f} °C, fuera del rango seguro ({TEMP_MIN:.1f} °C a {TEMP_MAX:.1f} °C). Revisar de inmediato.",
                priority="5",
                tags="rotating_light,thermometer",
            )

    if not rows:
        print("No se obtuvieron lecturas.")
        sys.exit(1)

    upsert_cold_chain(rows, sb_url, sb_key)
    print(f"SYNC FRIO 24/7 OK -> {len(rows)} lectura(s) guardada(s) en Supabase.")


if __name__ == "__main__":
    main()
