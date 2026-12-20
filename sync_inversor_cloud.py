import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

EQUIPO = "AGROELPINELCA"
GRID_MIN_V = float(os.environ.get("GRID_MIN_V") or "50.0")  # < 50V = sin red electrica
INV_MIN_V = float(os.environ.get("INV_MIN_V") or "50.0")    # < 50V = inversor sin salida


def get_env_required(name):
    val = (os.environ.get(name) or "").strip()
    if not val:
        raise ValueError(f"Falta la variable de entorno secreta: {name}")
    return val


def fetch_inversor(url):
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "ElPinel-CloudSync/1.0",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    if data.get("code") != 0 or not data.get("data"):
        raise RuntimeError(f"Respuesta inesperada de ValueClouds (code={data.get('code')})")
    return data["data"]


def get_prev_live_row(sb_url, sb_key):
    url = sb_url.rstrip("/") + "/rest/v1/energia?id=eq.inv_agroelpinel_live&select=red_v,inversor_v,estado,notas&limit=1"
    req = urllib.request.Request(
        url,
        headers={
            "apikey": sb_key,
            "Authorization": f"Bearer {sb_key}",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        if isinstance(data, list) and data:
            return data[0]
    except Exception as e:
        print(f"Aviso leyendo estado previo: {e}")
    return None


def _extract_map(pars):
    out = {}
    for group in (pars or {}).values():
        if not isinstance(group, list):
            continue
        for item in group:
            if isinstance(item, dict) and item.get("id"):
                out[item["id"]] = item.get("val")
    return out


def _to_float(val, default=0.0):
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def parse_inversor(payload):
    m = _extract_map(payload.get("pars"))
    estado = str(m.get("status") or "Desconocido").strip()

    red_w = _to_float(m.get("grid_active_sell_power"))
    red_v = _to_float(m.get("gd_grid_voltage"))
    pv_w = _to_float(m.get("pv_output_power"))
    pv_v = _to_float(m.get("pv_voltage"))
    bateria_w = _to_float(m.get("battery_active_discharging_power"))
    carga_w = _to_float(m.get("load_active_power"))
    inversor_v = _to_float(m.get("bc_phase_a_inverter_voltage"))
    pv_total_kwh = _to_float(m.get("energy_total"))
    red_total_kwh = _to_float(m.get("energy_total_from_grid"))
    carga_total_kwh = _to_float(m.get("load_energy_total"))

    now_dt = datetime.now(timezone.utc)
    bucket_10m = int(now_dt.timestamp()) // 600
    slot_dt = datetime.fromtimestamp(bucket_10m * 600, tz=timezone.utc)

    hay_red = red_v >= GRID_MIN_V
    hay_respaldo = inversor_v >= INV_MIN_V
    if hay_red:
        modo_txt = "Con red"
    elif hay_respaldo:
        modo_txt = "Sin red (con respaldo)"
    else:
        modo_txt = "APAGON TOTAL"

    base = {
        "equipo": EQUIPO,
        "estado": estado,
        "red_w": round(red_w, 1),
        "red_v": round(red_v, 1),
        "pv_w": round(pv_w, 1),
        "pv_v": round(pv_v, 1),
        "bateria_w": round(bateria_w, 1),
        "carga_w": round(carga_w, 1),
        "inversor_v": round(inversor_v, 1),
        "pv_total_kwh": round(pv_total_kwh, 2),
        "red_total_kwh": round(red_total_kwh, 2),
        "carga_total_kwh": round(carga_total_kwh, 2),
        "notas": f"Auto 24/7 ({modo_txt} • {estado} • Red {red_v:.0f}V)",
    }

    row_live = {**base, "id": "inv_agroelpinel_live", "fecha_hora": now_dt.isoformat()}
    row_hist = {**base, "id": f"inv_agroelpinel_{bucket_10m}", "fecha_hora": slot_dt.isoformat()}
    return [row_live, row_hist], row_live, hay_red, hay_respaldo


def send_ntfy_alert(topic, title, message, priority="3", tags="zap"):
    if not topic:
        return
    url = f"https://ntfy.sh/{topic}"
    req = urllib.request.Request(
        url,
        data=message.encode("utf-8"),
        headers={
            "Title": title.encode("ascii", "ignore").decode("ascii"),
            "Priority": str(priority),
            "Tags": tags,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            _ = resp.read()
        print(f"ALERTA ntfy enviada (p={priority}) -> {title}")
    except Exception as e:
        print(f"ERROR enviando alerta ntfy: {e}")


def upsert_energia(rows, sb_url, sb_key):
    url = sb_url.rstrip("/") + "/rest/v1/energia?on_conflict=id"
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
    inversor_url = get_env_required("INVERSOR_URL")
    sb_url = get_env_required("SUPABASE_URL")
    sb_key = get_env_required("SUPABASE_KEY")
    ntfy_topic = (os.environ.get("NTFY_TOPIC") or "").strip()

    prev = get_prev_live_row(sb_url, sb_key)
    prev_hay_red = (_to_float(prev.get("red_v")) >= GRID_MIN_V) if prev else True

    try:
        payload = fetch_inversor(inversor_url)
    except Exception as e:
        print(f"ERROR inversor sin respuesta: {e}")
        send_ntfy_alert(
            ntfy_topic,
            f"SIN RESPUESTA INVERSOR: {EQUIPO}",
            f"El inversor {EQUIPO} no respondio en ValueClouds. Posible apagon o caida de internet en la tienda.",
            priority="5",
            tags="rotating_light,warning",
        )
        sys.exit(1)

    rows, row, hay_red, hay_respaldo = parse_inversor(payload)
    print(
        f"Lectura inversor: {row['equipo']} | {row['estado']} | "
        f"Red {row['red_w']:.0f}W ({row['red_v']:.0f}V) | "
        f"Inv {row['inversor_v']:.1f}V | PV {row['pv_w']:.0f}W | "
        f"Carga {row['carga_w']:.0f}W | Bat {row['bateria_w']:.0f}W"
    )

    if not hay_red and not hay_respaldo:
        # Unico caso critico de energia: ni red ni salida del inversor
        send_ntfy_alert(
            ntfy_topic,
            f"APAGON TOTAL: {row['equipo']}",
            f"Sin red ({row['red_v']:.0f}V) y sin salida del inversor ({row['inversor_v']:.1f}V). "
            f"Estado: {row['estado']}. Revisar la tienda y la cava.",
            priority="5",
            tags="rotating_light,zap",
        )
    elif not hay_red and prev_hay_red:
        # Aviso tranquilo una sola vez al cambiar a respaldo (sin alarma exagerada)
        send_ntfy_alert(
            ntfy_topic,
            f"Sin red (con respaldo): {row['equipo']}",
            f"Se fue la red ({row['red_v']:.0f}V), pero el inversor mantiene energia ({row['inversor_v']:.1f}V). "
            f"Carga: {row['carga_w']:.0f}W | Solar: {row['pv_w']:.0f}W.",
            priority="3",
            tags="zap",
        )
    elif hay_red and not prev_hay_red:
        # Aviso tranquilo una sola vez cuando vuelve la red
        send_ntfy_alert(
            ntfy_topic,
            f"Luz restablecida: {row['equipo']}",
            f"Volvio la red electrica ({row['red_v']:.0f}V). Estado: {row['estado']}.",
            priority="3",
            tags="white_check_mark,zap",
        )

    upsert_energia(rows, sb_url, sb_key)
    print("SYNC INVERSOR 24/7 OK -> fila live + historial 10m guardados en Supabase.")


if __name__ == "__main__":
    main()
