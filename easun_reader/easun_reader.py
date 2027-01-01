#!/usr/bin/env python3

import argparse
import json
import os
import queue
import time
from datetime import datetime, timezone

try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo("Europe/Vienna")
except Exception:
    LOCAL_TZ = None

import serial

DEFAULT_PORT = "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_AQ02YZQL-if00-port0"
COMMAND_QUEUE = queue.Queue()

# Bestätigte HEEP1-Code-Zuordnungen (FW 0020.04)
OUTPUT_PRIORITY_BY_CODE = {"0": "SUB", "1": "SBU", "2": "SUF", "3": "PEC"}
AC_INPUT_RANGE_BY_CODE = {"0": "Appliance (APL)", "1": "UPS"}
CHARGER_PRIORITY_BY_CODE = {"0": "CSO", "1": "SNU", "2": "0S0", "3": "Sot"}
OPERATING_MODE_BY_CODE = {"L": "Netzbetrieb", "B": "Batteriebetrieb", "S": "Standby"}

# Ab dieser gemessenen Spannung gilt der AC-Ausgang als eingeschaltet
AC_OUTPUT_ON_VOLTAGE = 50.0

# Alte, nicht unterstützte oder jetzt als Steuerung geführte HA-Entitäten bereinigen
DEPRECATED_ENTITIES = [
    ("select", "eco_mode"),
    ("number", "battery_reboot_voltage"),
    ("number", "battery_low_voltage"),
    ("sensor", "heep1_voltage_16"),
    ("sensor", "heep2_voltage_04"),
    ("sensor", "heep2_voltage_05"),
    ("sensor", "heep2_window_14"),
]

# ---------------------------------------------------------------------------
# Zeit- und Zahlen-Helfer
# ---------------------------------------------------------------------------

def local_now():
    return datetime.now(LOCAL_TZ) if LOCAL_TZ else datetime.now()

def parse_float(val) -> float:
    return float(str(val).strip().replace(",", "."))

def fmt_voltage(prefix: str, val) -> str:
    return f"{prefix}{parse_float(val):04.1f}"

def format_hgen_time(time_str: str) -> str:
    s = time_str.strip()
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(s, fmt).strftime("%H:%M")
        except ValueError:
            continue
    return s

def format_hgen_datetime(date_str: str, time_str: str):
    d = date_str.strip()
    t = time_str.strip()
    for fmt in ("%y%m%d %H:%M:%S", "%y%m%d %H:%M"):
        try:
            dt = datetime.strptime(f"{d} {t}", fmt)
            return dt.strftime("%d.%m.%Y %H:%M")
        except ValueError:
            continue
    return None

def format_window(raw: str) -> str:
    return f"{raw[:2]}-{raw[2:4]}"

def build_output_window_cmd(val: str) -> str:
    start, stop = (int(h) for h in val.split("-"))
    if not (0 <= start <= 23 and 0 <= stop <= 23):
        raise ValueError(f"Ungültiges Zeitfenster: {val!r} (z. B. '11-22', '00-00' = kein Zeitplan)")
    return f"^S???DALT{start:02d}00-{stop:02d}00"

def build_set_time_cmd(val: str) -> str:
    s = val.strip()
    if not s:
        raise ValueError("Leere Eingabe – kein Zeitbefehl gesendet.")

    if s.lower() in ("jetzt", "now"):
        dt = local_now()
    elif s.isdigit() and len(s) == 12:
        dt = datetime.strptime(s, "%y%m%d%H%M%S")
    else:
        s_norm = " ".join(s.replace("T", " ").split())
        dt = None
        for fmt in (
            "%d.%m.%Y %H:%M:%S",
            "%d.%m.%Y %H:%M",
            "%d.%m.%y %H:%M:%S",
            "%d.%m.%y %H:%M",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
        ):
            try:
                dt = datetime.strptime(s_norm, fmt)
                break
            except ValueError:
                continue

        if dt is None:
            today = local_now()
            for fmt in ("%H:%M:%S", "%H:%M"):
                try:
                    t = datetime.strptime(s_norm, fmt)
                    dt = today.replace(hour=t.hour, minute=t.minute, second=t.second, microsecond=0)
                    break
                except ValueError:
                    continue

        if dt is None:
            raise ValueError(
                f"Ungültiges Zeitformat: {val!r} (z. B. '12:05', '28.12.2026 12:05', 'jetzt')"
            )

    return f"^S???DAT{dt.strftime('%y%m%d%H%M%S')}"

# ---------------------------------------------------------------------------
# Steuerbefehle (PI30 mit CRC)
# ---------------------------------------------------------------------------
COMMAND_MAP = {
    "output_priority": {
        "SUB": "POP00",
        "SBU": "POP01",
        "SUF": "POP02",
        "PEC": "POP03",
    },
    "ac_input_range": {
        "Appliance (APL)": "PGR00",
        "UPS": "PGR01",
    },
    "charger_priority": {
        "CSO": "PCP00",
        "SNU": "PCP01",
        "0S0": "PCP02",
        "Sot": "PCP03",
    },
    "max_utility_charge_current": {
        "2A": "MUCHGC002",
        "10A": "MUCHGC010",
        "20A": "MUCHGC020",
        "30A": "MUCHGC030",
    },
    # 60A bewusst ausgelassen (EA-24V-100Ah Datenblatt-Limit: 50A)
    "max_total_charge_current": {
        "10A": "MNCHGC010",
        "20A": "MNCHGC020",
        "30A": "MNCHGC030",
        "40A": "MNCHGC040",
        "50A": "MNCHGC050",
    },
    "back_to_grid_voltage": lambda val: fmt_voltage("PBCV", val),
    "back_to_battery_voltage": lambda val: fmt_voltage("PBDV", val),
    "bulk_charging_voltage": lambda val: fmt_voltage("PCVV", val),
    "floating_charging_voltage": lambda val: fmt_voltage("PBFT", val),
    "low_dc_cutoff_voltage": lambda val: fmt_voltage("PSDV", val),
    "ac_output": {
        "ON": "MAINREMOTESW1",
        "OFF": "MAINREMOTESW0",
    },
    "output_window": build_output_window_cmd,
    "set_time": build_set_time_cmd,
    "sync_time_now": lambda _val: f"^S???DAT{local_now().strftime('%y%m%d%H%M%S')}",
    "set_time_1205": lambda _val: f"^S???DAT{local_now().replace(hour=12, minute=5, second=0, microsecond=0).strftime('%y%m%d%H%M%S')}",
    "set_time_1305": lambda _val: f"^S???DAT{local_now().replace(hour=13, minute=5, second=0, microsecond=0).strftime('%y%m%d%H%M%S')}",
}

# ---------------------------------------------------------------------------
# Protokoll-Parser (H-Protokoll, ohne CRC)
# ---------------------------------------------------------------------------

def fields(response: str):
    response = response.strip()
    if response.startswith("(NAK"):
        raise ValueError(f"NAK vom Wechselrichter: {response!r}")
    if not response.startswith("("):
        raise ValueError(f"Unerwartete Antwort: {response!r}")
    return response[1:].split()

def require_count(command: str, f, count: int):
    if len(f) < count:
        raise ValueError(f"{command}: mindestens {count} Felder erwartet, erhalten {len(f)}: {f}")

def parse_hop(response: str):
    f = fields(response)
    require_count("HOP", f, 9)
    return {
        "output_voltage": float(f[0]),
        "output_frequency": float(f[1]),
        "output_apparent_power": int(f[2]),
        "output_active_power": int(f[3]),
        "output_load": int(f[4]),
        "dc_bus_voltage": int(f[5]),
        "rated_power": int(f[6]),
        "output_current": float(f[7]),
        "output_status_code": f[8],
        "ac_output": "ON" if float(f[0]) >= AC_OUTPUT_ON_VOLTAGE else "OFF",
    }

def parse_hsts(response: str):
    f = fields(response)
    require_count("HSTS", f, 2)
    return {
        "operating_mode": OPERATING_MODE_BY_CODE.get(f[1][0], f[1][0]),
        "status_raw": " ".join(f),
    }

def parse_hgrid(response: str):
    f = fields(response)
    require_count("HGRID", f, 7)
    grid_power = int(f[6])
    return {
        "grid_voltage": float(f[0]),
        "grid_frequency": float(f[1]),
        "grid_high_voltage_limit": int(f[2]),
        "grid_low_voltage_limit": int(f[3]),
        "grid_high_frequency_limit": int(f[4]),
        "grid_low_frequency_limit": int(f[5]),
        "grid_active_power": grid_power,
        "grid_import_power": grid_power if grid_power > 0 else 0,
        "grid_export_power": abs(grid_power) if grid_power < 0 else 0,
    }

def parse_hbat(response: str):
    f = fields(response)
    require_count("HBAT", f, 8)
    return {
        "battery_series_count": int(f[0]),
        "battery_voltage": float(f[1]),
        "battery_capacity": int(f[2]),
        "battery_charging_current_tentative": int(f[3]),
        "battery_discharging_current_tentative": int(f[4]),
        "battery_dc_bus_voltage": int(f[5]),
        "battery_flags_1": f[6],
        "battery_flags_2": f[7],
    }

def parse_hpv(response: str):
    f = fields(response)
    require_count("HPV", f, 9)
    return {
        "pv_voltage": float(f[0]),
        "pv_current": float(f[1]),
        "pv_power": int(f[2]),
        "pv_raw_3": f[3],
        "pv_raw_4": f[4],
        "pv_operating_mode_tentative": int(f[5]),
        "pv_max_voltage": float(f[6]),
        "pv_raw_7": f[7],
        "pv_max_power": int(f[8]),
    }

def parse_htemp(response: str):
    f = fields(response)
    require_count("HTEMP", f, 8)
    return {
        "pv_temperature": int(f[0]),
        "inverter_temperature": int(f[1]),
        "boost_temperature": int(f[2]),
        "fan_state_tentative": int(f[3]),
        "secondary_temperature_tentative": int(f[4]),
        "fan_1_speed_raw": int(f[5]),
        "fan_2_speed_raw": int(f[6]),
        "temperature_flags": f[7],
    }

def parse_hgen(response: str):
    f = fields(response)
    require_count("HGEN", f, 7)
    return {
        "inverter_date": f[0],
        "inverter_time": format_hgen_time(f[1]),
        "pv_energy_today": float(f[2]),
        "pv_energy_month": float(f[3]),
        "pv_energy_year": float(f[4]),
        "pv_energy_total": float(f[5]),
        "generation_flags": f[6],
    }

def parse_himsg1(response: str):
    f = fields(response)
    require_count("HIMSG1", f, 3)
    return {
        "software_version": f[0],
        "software_date": f[1],
        "firmware_variant": f[2],
    }

def parse_himsg2(response: str):
    f = fields(response)
    require_count("HIMSG2", f, 5)
    return {
        "himsg2_raw": " ".join(f),
        "_attrs_himsg2": {
            "f00_power_a_tentative": int(f[0]),
            "f01_power_b_tentative": int(f[1]),
            "f02_dynamic_raw": int(f[2]),
            "f03_power_c_tentative": int(f[3]),
            "f04_flags": f[4],
        },
    }

def parse_heep1(response: str):
    f = fields(response)
    require_count("HEEP1", f, 19)
    ac_code = f[3][0] if f[3] else ""
    charger_code = f[4][-1] if f[4] else ""

    data = {
        "heep1_raw": " ".join(f),
        "floating_charging_voltage": float(f[15]),
        "low_dc_cutoff_voltage": float(f[16]),
        "bulk_charging_voltage": float(f[14]),
        "_attrs_heep1": {
            "f00_output_priority_confirmed": int(f[0]),
            "f01_max_total_charge_a_tentative": int(f[1]),
            "f02_max_utility_charge_a_tentative": int(f[2]),
            "f03_packed_config": f[3],
            "f03_ac_input_range_confirmed": ac_code,
            "f04_charger_priority_raw": f[4],
            "f04_charger_priority_confirmed": charger_code,
            "f05_raw": int(f[5]),
            "f06_flag": int(f[6]),
            "f07_flag": int(f[7]),
            "f08_flag": int(f[8]),
            "f09_flag": int(f[9]),
            "f10_raw": int(f[10]),
            "f11_raw": int(f[11]),
            "f12_raw": int(f[12]),
            "f13_raw": int(f[13]),
            "f14_bulk_voltage_tentative": float(f[14]),
            "f15_float_voltage_confirmed": float(f[15]),
            "f16_low_dc_cutoff_confirmed": float(f[16]),
            "f17_raw": int(f[17]),
            "f18_raw": int(f[18]),
        },
    }

    if f[0] in OUTPUT_PRIORITY_BY_CODE:
        data["output_priority"] = OUTPUT_PRIORITY_BY_CODE[f[0]]
    total_opt = f"{int(f[1])}A"
    if total_opt in SELECTS["max_total_charge_current"]["options"]:
        data["max_total_charge_current"] = total_opt
    util_opt = f"{int(f[2])}A"
    if util_opt in SELECTS["max_utility_charge_current"]["options"]:
        data["max_utility_charge_current"] = util_opt
    if ac_code in AC_INPUT_RANGE_BY_CODE:
        data["ac_input_range"] = AC_INPUT_RANGE_BY_CODE[ac_code]
    if charger_code in CHARGER_PRIORITY_BY_CODE:
        data["charger_priority"] = CHARGER_PRIORITY_BY_CODE[charger_code]

    return data

def parse_heep2(response: str):
    f = fields(response)
    require_count("HEEP2", f, 17)
    return {
        "heep2_raw": " ".join(f),
        "back_to_grid_voltage": float(f[4]),
        "back_to_battery_voltage": float(f[5]),
        "heep2_voltage_01": float(f[1]),
        "heep2_voltage_03": float(f[3]),
        "heep2_voltage_07": float(f[7]),
        "heep2_window_12": format_window(f[12]),
        "output_window": format_window(f[14]),
        "heep2_voltage_15": float(f[15]),
        "_attrs_heep2": {
            "f00_flag": int(f[0]),
            "f01_voltage": float(f[1]),
            "f02_raw": int(f[2]),
            "f03_voltage": float(f[3]),
            "f04_back_to_grid_confirmed": float(f[4]),
            "f05_back_to_battery_confirmed": float(f[5]),
            "f06_flag": int(f[6]),
            "f07_voltage": float(f[7]),
            "f08_raw": int(f[8]),
            "f09_raw": int(f[9]),
            "f10_raw": int(f[10]),
            "f11_raw": f[11],
            "f12_window_1": f[12],
            "f13_raw": f[13],
            "f14_window_2": f[14],
            "f15_voltage": float(f[15]),
            "f16_raw": f[16],
        },
    }

def parse_heep3(response: str):
    f = fields(response)
    require_count("HEEP3", f, 13)
    return {
        "heep3_raw": " ".join(f),
        "heep3_voltage_04": float(f[4]),
        "heep3_rated_power_05": int(f[5]),
        "_attrs_heep3": {
            "f00_cal": int(f[0]),
            "f01_cal": int(f[1]),
            "f02_cal": int(f[2]),
            "f03_raw": int(f[3]),
            "f04_voltage": float(f[4]),
            "f05_rated_power": int(f[5]),
            "f06_raw": int(f[6]),
            "f07_raw": int(f[7]),
            "f08_raw": int(f[8]),
            "f09_raw": int(f[9]),
            "f10_cal": int(f[10]),
            "f11_raw": f[11],
            "f12_flags": f[12],
        },
    }

TELEMETRY_COMMANDS = {
    "HSTS": parse_hsts,
    "HOP": parse_hop,
    "HGRID": parse_hgrid,
    "HBAT": parse_hbat,
    "HPV": parse_hpv,
    "HTEMP": parse_htemp,
    "HGEN": parse_hgen,
}

INFO_COMMANDS = {
    "HIMSG1": parse_himsg1,
    "HIMSG2": parse_himsg2,
}

SETTINGS_COMMANDS = {
    "HEEP1": parse_heep1,
    "HEEP2": parse_heep2,
    "HEEP3": parse_heep3,
}

# ---------------------------------------------------------------------------
# Serielle Kommunikation & PI30-CRC
# ---------------------------------------------------------------------------

def crc_pi30(command: str) -> bytes:
    crc = 0
    for char in command:
        crc = (crc ^ (ord(char) << 8)) & 0xFFFF
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF

    crc_high = (crc >> 8) & 0xFF
    crc_low = crc & 0xFF

    if crc_high in (0x28, 0x0D, 0x0A):
        crc_high += 1
    if crc_low in (0x28, 0x0D, 0x0A):
        crc_low += 1

    return bytes([crc_high, crc_low])

def query(ser, command: str, use_crc: bool = False, verify_crc: bool = False) -> str:
    ser.reset_input_buffer()
    if use_crc:
        request = command.encode("ascii") + crc_pi30(command) + b"\r"
    else:
        request = (command + "\r").encode("ascii")

    ser.write(request)
    ser.flush()

    raw = ser.read_until(b"\r")
    if not raw:
        raise TimeoutError(f"{command}: keine Antwort (Timeout)")

    payload = raw.rstrip(b"\r")
    if verify_crc:
        if len(payload) < 2:
            raise ValueError(f"{command}: Antwort zu kurz für CRC: {raw!r}")
        body, recv_crc = payload[:-2], payload[-2:]
        text = body.decode("ascii", errors="ignore")
        expected_crc = crc_pi30(text)
        if recv_crc != expected_crc:
            raise ValueError(
                f"{command}: CRC-Fehler (erwartet {expected_crc!r}, erhalten {recv_crc!r}, Text={text!r})"
            )
        return text

    return payload.decode("ascii", errors="ignore")

def poll_group(ser, commands: dict):
    values = {}
    attrs = {}
    raw = {}
    errors = {}
    successful = 0

    for cmd, parser in commands.items():
        try:
            response = query(ser, cmd, use_crc=False, verify_crc=False)
            raw[cmd] = response
            parsed = parser(response)
            for k, v in parsed.items():
                if k.startswith("_attrs_"):
                    attrs[k[len("_attrs_"):]] = v
                else:
                    values[k] = v
            successful += 1
        except Exception as exc:
            errors[cmd] = str(exc)
        time.sleep(0.10)

    return values, attrs, raw, errors, successful

# ---------------------------------------------------------------------------
# MQTT Callbacks
# ---------------------------------------------------------------------------

def on_connect(client, userdata, flags, rc, properties=None):
    topic = f"{userdata['mqtt_topic']}/set/#"
    client.subscribe(topic)
    print(f"MQTT verbunden (rc={rc}), abonniert: {topic}", flush=True)

def on_message(client, userdata, msg):
    payload = msg.payload.decode("utf-8", errors="ignore").strip()
    COMMAND_QUEUE.put((msg.topic, payload))
    print(f"Empfangener Befehl: {msg.topic} -> {payload}", flush=True)

# ---------------------------------------------------------------------------
# Home Assistant Entities (verständliche Namen)
# ---------------------------------------------------------------------------
SENSORS = {
    # Ausgang (HOP)
    "output_voltage": {"name": "Ausgangsspannung", "unit": "V", "device_class": "voltage", "state_class": "measurement"},
    "output_frequency": {"name": "Ausgangsfrequenz", "unit": "Hz", "device_class": "frequency", "state_class": "measurement"},
    "output_apparent_power": {"name": "Ausgang Scheinleistung", "unit": "VA", "device_class": "apparent_power", "state_class": "measurement"},
    "output_active_power": {"name": "Ausgang Wirkleistung", "unit": "W", "device_class": "power", "state_class": "measurement"},
    "output_load": {"name": "Ausgangslast", "unit": "%", "state_class": "measurement"},
    "output_current": {"name": "Ausgangsstrom", "unit": "A", "device_class": "current", "state_class": "measurement"},
    "dc_bus_voltage": {"name": "DC-Bus-Spannung", "unit": "V", "device_class": "voltage", "state_class": "measurement"},
    "rated_power": {"name": "Nennleistung", "unit": "VA", "entity_category": "diagnostic"},
    "output_status_code": {"name": "Ausgang Statuscode", "entity_category": "diagnostic"},

    # Status (HSTS)
    "operating_mode": {"name": "Betriebsmodus", "icon": "mdi:state-machine"},
    "status_raw": {"name": "Status (Rohdaten)", "entity_category": "diagnostic"},

    # Netz (HGRID)
    "grid_voltage": {"name": "Netzspannung", "unit": "V", "device_class": "voltage", "state_class": "measurement"},
    "grid_frequency": {"name": "Netzfrequenz", "unit": "Hz", "device_class": "frequency", "state_class": "measurement"},
    "grid_active_power": {"name": "Netzleistung (Bezug/Einspeisung)", "unit": "W", "device_class": "power", "state_class": "measurement"},
    "grid_import_power": {"name": "Netzbezug Leistung", "unit": "W", "device_class": "power", "state_class": "measurement", "icon": "mdi:transmission-tower-import"},
    "grid_export_power": {"name": "Netzeinspeisung Leistung", "unit": "W", "device_class": "power", "state_class": "measurement", "icon": "mdi:transmission-tower-export"},
    "grid_high_voltage_limit": {"name": "Netz Spannungslimit hoch", "unit": "V", "entity_category": "diagnostic"},
    "grid_low_voltage_limit": {"name": "Netz Spannungslimit niedrig", "unit": "V", "entity_category": "diagnostic"},
    "grid_high_frequency_limit": {"name": "Netz Frequenzlimit hoch", "unit": "Hz", "entity_category": "diagnostic"},
    "grid_low_frequency_limit": {"name": "Netz Frequenzlimit niedrig", "unit": "Hz", "entity_category": "diagnostic"},

    # Batterie (HBAT)
    "battery_voltage": {"name": "Batteriespannung", "unit": "V", "device_class": "voltage", "state_class": "measurement", "precision": 1},
    "battery_capacity": {"name": "Batteriekapazität", "unit": "%", "device_class": "battery", "state_class": "measurement"},
    "battery_series_count": {"name": "Batterie Serienanzahl", "entity_category": "diagnostic"},
    "battery_charging_current_tentative": {"name": "Batterie Ladestrom", "unit": "A", "device_class": "current", "state_class": "measurement", "entity_category": "diagnostic"},
    "battery_discharging_current_tentative": {"name": "Batterie Entladestrom", "unit": "A", "device_class": "current", "state_class": "measurement", "entity_category": "diagnostic"},
    "battery_dc_bus_voltage": {"name": "Batterie DC-Bus-Spannung", "unit": "V", "device_class": "voltage", "state_class": "measurement", "entity_category": "diagnostic"},
    "battery_flags_1": {"name": "Batterie Statusbits 1", "entity_category": "diagnostic"},
    "battery_flags_2": {"name": "Batterie Statusbits 2", "entity_category": "diagnostic"},

    # PV (HPV)
    "pv_voltage": {"name": "PV-Spannung", "unit": "V", "device_class": "voltage", "state_class": "measurement", "precision": 1},
    "pv_current": {"name": "PV-Strom", "unit": "A", "device_class": "current", "state_class": "measurement"},
    "pv_power": {"name": "PV-Leistung", "unit": "W", "device_class": "power", "state_class": "measurement"},
    "pv_operating_mode_tentative": {"name": "PV Betriebsmodus", "entity_category": "diagnostic"},
    "pv_max_voltage": {"name": "PV Max-Spannung", "unit": "V", "entity_category": "diagnostic", "precision": 1},
    "pv_max_power": {"name": "PV Max-Leistung", "unit": "W", "entity_category": "diagnostic"},
    "pv_raw_3": {"name": "PV Zusatzwert 3", "entity_category": "diagnostic"},
    "pv_raw_4": {"name": "PV Zusatzwert 4", "entity_category": "diagnostic"},
    "pv_raw_7": {"name": "PV Zusatzwert 7", "entity_category": "diagnostic"},

    # Temperaturen & Lüfter (HTEMP)
    "pv_temperature": {"name": "PV-Temperatur", "unit": "°C", "device_class": "temperature", "state_class": "measurement"},
    "inverter_temperature": {"name": "Wechselrichter-Temperatur", "unit": "°C", "device_class": "temperature", "state_class": "measurement"},
    "boost_temperature": {"name": "Boost-Temperatur", "unit": "°C", "device_class": "temperature", "state_class": "measurement"},
    "secondary_temperature_tentative": {"name": "Zusatztemperatur", "unit": "°C", "device_class": "temperature", "state_class": "measurement", "entity_category": "diagnostic"},
    "fan_state_tentative": {"name": "Lüfterstatus", "entity_category": "diagnostic"},
    "fan_1_speed_raw": {"name": "Lüfter 1 Drehzahl", "entity_category": "diagnostic"},
    "fan_2_speed_raw": {"name": "Lüfter 2 Drehzahl", "entity_category": "diagnostic"},
    "temperature_flags": {"name": "Temperatur-Statusbits", "entity_category": "diagnostic"},

    # Ertrag & Zeit (HGEN)
    "pv_energy_today": {"name": "PV-Energie heute", "unit": "kWh", "device_class": "energy", "state_class": "total_increasing"},
    "pv_energy_month": {"name": "PV-Energie Monat", "unit": "kWh", "device_class": "energy", "state_class": "total_increasing"},
    "pv_energy_year": {"name": "PV-Energie Jahr", "unit": "kWh", "device_class": "energy", "state_class": "total_increasing"},
    "pv_energy_total": {"name": "PV-Energie gesamt", "unit": "kWh", "device_class": "energy", "state_class": "total_increasing"},
    "inverter_date": {"name": "Wechselrichter Datum", "icon": "mdi:calendar", "entity_category": "diagnostic"},
    "inverter_time": {"name": "Wechselrichter Uhrzeit", "icon": "mdi:clock-outline", "entity_category": "diagnostic"},
    "generation_flags": {"name": "Ertrag-Statusbits", "entity_category": "diagnostic"},

    # Firmware & Geräteinfo (HIMSG1 / HIMSG2)
    "software_version": {"name": "Software-Version", "entity_category": "diagnostic"},
    "software_date": {"name": "Software-Datum", "entity_category": "diagnostic"},
    "firmware_variant": {"name": "Firmware-Variante", "entity_category": "diagnostic"},
    "himsg2_raw": {"name": "Geräteinfo 2 (Rohdaten)", "entity_category": "diagnostic", "attributes_topic": "himsg2"},

    # EEPROM-Konfigurationsblöcke (mit allen Einzelfeldern als HA-Attribute)
    "heep1_raw": {"name": "Speicherblock HEEP1", "entity_category": "diagnostic", "attributes_topic": "heep1"},
    "heep2_raw": {"name": "Speicherblock HEEP2", "entity_category": "diagnostic", "attributes_topic": "heep2"},
    "heep3_raw": {"name": "Speicherblock HEEP3", "entity_category": "diagnostic", "attributes_topic": "heep3"},

    # Verbleibende, noch nicht fest zugeordnete Felder aus HEEP2 / HEEP3
    "heep2_voltage_01": {"name": "Spannungsschwelle HEEP2[1] (prüfen)", "unit": "V", "device_class": "voltage", "entity_category": "diagnostic", "precision": 1},
    "heep2_voltage_03": {"name": "Spannungsschwelle HEEP2[3] (prüfen)", "unit": "V", "device_class": "voltage", "entity_category": "diagnostic", "precision": 1},
    "heep2_voltage_07": {"name": "Spannungsschwelle HEEP2[7] (prüfen)", "unit": "V", "device_class": "voltage", "entity_category": "diagnostic", "precision": 1},
    "heep2_window_12": {"name": "Menü 48/49: AC-Ausgang Zeitplan (prüfen)", "icon": "mdi:clock-outline", "entity_category": "diagnostic"},
    "heep2_voltage_15": {"name": "Spannungsschwelle HEEP2[15] (prüfen)", "unit": "V", "device_class": "voltage", "entity_category": "diagnostic", "precision": 1},
    "heep3_voltage_04": {"name": "Spannungsschwelle HEEP3[4] (prüfen)", "unit": "V", "device_class": "voltage", "entity_category": "diagnostic", "precision": 1},
    "heep3_rated_power_05": {"name": "Nennleistung HEEP3[5]", "unit": "W", "entity_category": "diagnostic"},

    # Rückmeldung für gesendete Steuerbefehle
    "last_command_status": {"name": "Letzter Steuerbefehl", "icon": "mdi:message-check-outline", "entity_category": "diagnostic"},
}

SELECTS = {
    "output_priority": {"name": "Menü 01: Ausgangspriorität", "options": ["SUB", "SBU", "SUF", "PEC"], "icon": "mdi:power-flow"},
    "max_total_charge_current": {"name": "Menü 02: Gesamt-Ladestrom", "options": ["10A", "20A", "30A", "40A", "50A"], "icon": "mdi:battery-charging-high"},
    "ac_input_range": {"name": "Menü 03: AC-Eingangsbereich", "options": ["Appliance (APL)", "UPS"], "icon": "mdi:current-ac"},
    "max_utility_charge_current": {"name": "Menü 11: Netz-Ladestrom", "options": ["2A", "10A", "20A", "30A"], "icon": "mdi:current-dc"},
    "charger_priority": {"name": "Menü 16: Ladequelle", "options": ["CSO", "SNU", "0S0", "Sot"], "icon": "mdi:battery-charging"},
}

NUMBERS = {
    "back_to_grid_voltage": {"name": "Menü 12: Rückkehr zum Netz", "min": 22.0, "max": 25.5, "step": 0.5, "unit": "V", "icon": "mdi:flash-alert"},
    "back_to_battery_voltage": {"name": "Menü 13: Rückkehr zur Batterie", "min": 24.0, "max": 29.0, "step": 0.5, "unit": "V", "icon": "mdi:battery-arrow-up"},
    "bulk_charging_voltage": {"name": "Menü 26: Bulk-Ladespannung", "min": 24.0, "max": 30.0, "step": 0.1, "unit": "V", "icon": "mdi:battery-charging-100"},
    "floating_charging_voltage": {"name": "Menü 27: Float-Ladespannung", "min": 24.0, "max": 30.0, "step": 0.1, "unit": "V", "icon": "mdi:battery-charging-outline"},
    "low_dc_cutoff_voltage": {"name": "Menü 29: DC-Abschaltspannung", "min": 20.0, "max": 26.0, "step": 0.1, "unit": "V", "icon": "mdi:power-plug-off"},
}

SWITCHES = {
    "ac_output": {"name": "AC-Ausgang 230V", "icon": "mdi:power-socket-de"},
}

TEXTS = {
    "output_window": {
        "name": "Menü 67/68: Ausgang Zeitfenster",
        "icon": "mdi:clock-outline",
        "mode": "text",
        "pattern": "^([01][0-9]|2[0-3])-([01][0-9]|2[0-3])$",
    },
    "set_time": {
        "name": "Uhrzeit setzen",
        "icon": "mdi:clock-edit-outline",
        "mode": "text",
    },
}

BUTTONS = {
    "set_time_1205": {
        "name": "Uhrzeit auf 12:05 setzen",
        "icon": "mdi:clock-start",
    },
    "set_time_1305": {
        "name": "Uhrzeit auf 13:05 setzen",
        "icon": "mdi:clock-end",
    },
    "sync_time_now": {
        "name": "Uhrzeit mit Systemzeit abgleichen",
        "icon": "mdi:clock-check-outline",
    },
    "refresh_settings": {
        "name": "Speicherblöcke (HEEP1–3) neu lesen",
        "icon": "mdi:refresh",
    },
}

def create_mqtt_client(args):
    import paho.mqtt.client as mqtt
    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=args.device_id)
    except (AttributeError, TypeError):
        client = mqtt.Client(client_id=args.device_id)

    if args.mqtt_user:
        client.username_pw_set(args.mqtt_user, args.mqtt_password)

    client.user_data_set({"mqtt_topic": args.mqtt_topic})
    client.on_connect = on_connect
    client.on_message = on_message

    availability_topic = f"{args.mqtt_topic}/availability"
    client.will_set(availability_topic, payload="offline", qos=1, retain=True)
    client.connect(args.mqtt_host, args.mqtt_port, keepalive=60)
    client.loop_start()
    return client

def publish_discovery(client, args):
    state_topic = f"{args.mqtt_topic}/state"
    availability_topic = f"{args.mqtt_topic}/availability"

    device = {
        "identifiers": [args.device_id],
        "name": args.device_name,
        "manufacturer": "EASun",
        "model": "Hybrid Inverter SMT-III",
    }

    for domain, key in DEPRECATED_ENTITIES:
        client.publish(f"{args.discovery_prefix}/{domain}/{args.device_id}/{key}/config", "", qos=1, retain=True)

    for key, sensor in SENSORS.items():
        config = {
            "name": sensor["name"],
            "unique_id": f"{args.device_id}_{key}",
            "state_topic": state_topic,
            "value_template": f"{{{{ value_json.get('{key}') }}}}",
            "availability_topic": availability_topic,
            "device": device,
        }
        if "unit" in sensor:
            config["unit_of_measurement"] = sensor["unit"]
        if "precision" in sensor:
            config["suggested_display_precision"] = sensor["precision"]
        for attr in ("device_class", "state_class", "entity_category", "icon"):
            if attr in sensor:
                config[attr] = sensor[attr]
        if "attributes_topic" in sensor:
            config["json_attributes_topic"] = f"{args.mqtt_topic}/{sensor['attributes_topic']}"

        client.publish(f"{args.discovery_prefix}/sensor/{args.device_id}/{key}/config", json.dumps(config), qos=1, retain=True)

    for key, select in SELECTS.items():
        config = {
            "name": select["name"],
            "unique_id": f"{args.device_id}_{key}",
            "state_topic": state_topic,
            "command_topic": f"{args.mqtt_topic}/set/{key}",
            "value_template": f"{{{{ value_json.get('{key}') }}}}",
            "options": select["options"],
            "icon": select["icon"],
            "availability_topic": availability_topic,
            "device": device,
        }
        client.publish(f"{args.discovery_prefix}/select/{args.device_id}/{key}/config", json.dumps(config), qos=1, retain=True)

    for key, num in NUMBERS.items():
        config = {
            "name": num["name"],
            "unique_id": f"{args.device_id}_{key}",
            "state_topic": state_topic,
            "command_topic": f"{args.mqtt_topic}/set/{key}",
            "value_template": f"{{{{ value_json.get('{key}') }}}}",
            "min": num["min"],
            "max": num["max"],
            "step": num["step"],
            "mode": "box",
            "unit_of_measurement": num["unit"],
            "icon": num["icon"],
            "availability_topic": availability_topic,
            "device": device,
        }
        client.publish(f"{args.discovery_prefix}/number/{args.device_id}/{key}/config", json.dumps(config), qos=1, retain=True)

    for key, switch in SWITCHES.items():
        config = {
            "name": switch["name"],
            "unique_id": f"{args.device_id}_{key}",
            "state_topic": state_topic,
            "command_topic": f"{args.mqtt_topic}/set/{key}",
            "value_template": f"{{{{ value_json.get('{key}') }}}}",
            "icon": switch["icon"],
            "availability_topic": availability_topic,
            "device": device,
        }
        client.publish(f"{args.discovery_prefix}/switch/{args.device_id}/{key}/config", json.dumps(config), qos=1, retain=True)

    for key, txt in TEXTS.items():
        config = {
            "name": txt["name"],
            "unique_id": f"{args.device_id}_{key}",
            "state_topic": state_topic,
            "command_topic": f"{args.mqtt_topic}/set/{key}",
            "value_template": f"{{{{ value_json.get('{key}') }}}}",
            "mode": txt["mode"],
            "icon": txt["icon"],
            "availability_topic": availability_topic,
            "device": device,
        }
        if "pattern" in txt:
            config["pattern"] = txt["pattern"]
        client.publish(f"{args.discovery_prefix}/text/{args.device_id}/{key}/config", json.dumps(config), qos=1, retain=True)

    for key, btn in BUTTONS.items():
        config = {
            "name": btn["name"],
            "unique_id": f"{args.device_id}_{key}",
            "command_topic": f"{args.mqtt_topic}/set/{key}",
            "icon": btn["icon"],
            "availability_topic": availability_topic,
            "device": device,
        }
        client.publish(f"{args.discovery_prefix}/button/{args.device_id}/{key}/config", json.dumps(config), qos=1, retain=True)

def publish_state(client, args, state: dict, attrs: dict | None = None):
    if not client:
        return
    client.publish(f"{args.mqtt_topic}/state", json.dumps(state), qos=1, retain=True)
    if attrs:
        for attr_name, attr_data in attrs.items():
            client.publish(f"{args.mqtt_topic}/{attr_name}", json.dumps(attr_data), qos=1, retain=True)

def parse_args():
    parser = argparse.ArgumentParser(description="Read/Write EASUN SMT-III (FW 0020.04) over RS232")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--stdout", action="store_true", help="Print readings to stdout")
    mode.add_argument("--mqtt", action="store_true", help="Publish readings via MQTT")
    parser.add_argument("--port", default=DEFAULT_PORT, help="Serial port (default: FTDI by-id)")
    parser.add_argument("--interval", type=float, default=10.0, help="Live telemetry polling interval (s)")
    parser.add_argument("--settings-interval", type=float, default=60.0, help="HEEP1-3 polling interval (s)")
    parser.add_argument("--info-interval", type=float, default=3600.0, help="HIMSG1/2 polling interval (s)")
    parser.add_argument("--once", action="store_true", help="Read once and exit")
    parser.add_argument("--mqtt-host")
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument("--mqtt-user")
    parser.add_argument("--mqtt-password", default=os.environ.get("MQTT_PASSWORD"))
    parser.add_argument("--mqtt-topic", default="easun/inverter")
    parser.add_argument("--discovery-prefix", default="homeassistant")
    parser.add_argument("--device-id", default="easun_inverter")
    parser.add_argument("--device-name", default="EASUN Inverter")
    return parser.parse_args()

def main():
    args = parse_args()
    print("Starte EASun Python Reader...", flush=True)
    mqtt_client = create_mqtt_client(args) if args.mqtt else None
    if mqtt_client:
        publish_discovery(mqtt_client, args)

    state = {
        "set_time": "",
        "last_command_status": "Bereit",
    }
    cached_attrs = {}
    last_info_poll = 0.0
    last_settings_poll = 0.0

    try:
        while True:
            try:
                with serial.Serial(
                    args.port,
                    baudrate=2400,
                    bytesize=8,
                    parity=serial.PARITY_NONE,
                    stopbits=1,
                    timeout=2,
                ) as ser:
                    time.sleep(0.2)
                    ser.reset_input_buffer()
                    force_info_poll = True
                    force_settings_poll = True

                    while True:
                        # 1. Warteschlange deduplizieren (letzter Wert je Parameter gewinnt)
                        pending = {}
                        while not COMMAND_QUEUE.empty():
                            topic, payload = COMMAND_QUEUE.get()
                            pending[topic.split("/")[-1]] = payload

                        if pending:
                            force_hgen_poll = False
                            for command_key, payload in pending.items():
                                if command_key == "refresh_settings":
                                    force_info_poll = True
                                    force_settings_poll = True
                                    force_hgen_poll = True
                                    state["last_command_status"] = "Aktualisierung angefordert"
                                    continue

                                rs232_cmd = None
                                if command_key in COMMAND_MAP:
                                    mapping = COMMAND_MAP[command_key]
                                    if callable(mapping):
                                        try:
                                            rs232_cmd = mapping(payload)
                                        except Exception as ex:
                                            msg = f"FEHLER ({command_key}): {ex}"
                                            print(msg, flush=True)
                                            state["last_command_status"] = msg[:250]
                                            continue
                                    elif payload in mapping:
                                        rs232_cmd = mapping[payload]

                                if not rs232_cmd:
                                    msg = f"UNBEKANNT: {command_key} -> {payload}"
                                    print(msg, flush=True)
                                    state["last_command_status"] = msg[:250]
                                    continue

                                if command_key == "floating_charging_voltage":
                                    bulk = state.get("bulk_charging_voltage")
                                    if isinstance(bulk, (int, float)) and parse_float(payload) > bulk:
                                        print(
                                            f"Hinweis: Float ({payload} V) größer als aktueller Bulk ({bulk} V) – Firmware lehnt das meist mit NAK ab.",
                                            flush=True,
                                        )

                                try:
                                    print(f"Sende Befehl: {rs232_cmd}", flush=True)
                                    resp = query(ser, rs232_cmd, use_crc=True, verify_crc=True)
                                    print(f"Antwort: {resp!r}", flush=True)

                                    if resp.startswith("(ACK"):
                                        if command_key in ("set_time", "sync_time_now", "set_time_1205", "set_time_1305"):
                                            ts_raw = rs232_cmd[len("^S???DAT"):]
                                            state["set_time"] = datetime.strptime(ts_raw, "%y%m%d%H%M%S").strftime("%d.%m.%Y %H:%M:%S")
                                            force_hgen_poll = True
                                        elif command_key in NUMBERS:
                                            state[command_key] = parse_float(payload)
                                            force_settings_poll = True
                                        elif command_key not in SWITCHES:
                                            state[command_key] = payload
                                            force_settings_poll = True
                                        state["last_command_status"] = f"ACK: {rs232_cmd}"[:250]
                                    else:
                                        state["last_command_status"] = f"ABGELEHNT: {rs232_cmd} -> {resp}"[:250]
                                except Exception as ex:
                                    msg = f"FEHLER: {rs232_cmd} -> {ex}"
                                    print(msg, flush=True)
                                    state["last_command_status"] = msg[:250]

                                time.sleep(0.3)

                            if force_settings_poll:
                                time.sleep(0.4)
                                vals, attrs, _, errs, ok = poll_group(ser, SETTINGS_COMMANDS)
                                if ok:
                                    state.update(vals)
                                    cached_attrs.update(attrs)
                                    last_settings_poll = time.monotonic()
                                    force_settings_poll = False
                                if errs:
                                    print(f"HEEP-Lesefehler nach Befehl: {errs}", flush=True)

                            if force_hgen_poll:
                                time.sleep(0.3)
                                try:
                                    hgen_resp = query(ser, "HGEN", use_crc=False, verify_crc=False)
                                    state.update(parse_hgen(hgen_resp))
                                except Exception as ex:
                                    print(f"HGEN-Lesefehler nach Zeitbefehl: {ex}", flush=True)

                            publish_state(mqtt_client, args, state, cached_attrs)

                        # 2. Geräteinformationen (HIMSG1 / HIMSG2)
                        now_mono = time.monotonic()
                        all_raw = {}
                        all_errors = {}
                        if force_info_poll or (now_mono - last_info_poll >= args.info_interval):
                            vals, attrs, raw, errs, ok = poll_group(ser, INFO_COMMANDS)
                            all_raw.update(raw)
                            all_errors.update(errs)
                            if ok:
                                state.update(vals)
                                cached_attrs.update(attrs)
                                last_info_poll = now_mono
                                force_info_poll = False

                        # 3. Einstellungen (HEEP1 / HEEP2 / HEEP3)
                        if force_settings_poll or (now_mono - last_settings_poll >= args.settings_interval):
                            vals, attrs, raw, errs, ok = poll_group(ser, SETTINGS_COMMANDS)
                            all_raw.update(raw)
                            all_errors.update(errs)
                            if ok:
                                state.update(vals)
                                cached_attrs.update(attrs)
                                last_settings_poll = now_mono
                                force_settings_poll = False

                        # 4. Live-Telemetrie (HOP – HGEN)
                        t_vals, _, t_raw, t_errs, t_ok = poll_group(ser, TELEMETRY_COMMANDS)
                        all_raw.update(t_raw)
                        all_errors.update(t_errs)
                        if t_ok:
                            state.update(t_vals)
                            state["timestamp"] = datetime.now(timezone.utc).isoformat()
                            if not state["set_time"] and t_vals.get("inverter_date") and t_vals.get("inverter_time"):
                                formatted = format_hgen_datetime(t_vals["inverter_date"], t_vals["inverter_time"])
                                if formatted:
                                    state["set_time"] = formatted

                        if args.stdout:
                            out = dict(state)
                            out["_attrs"] = cached_attrs
                            out["_raw"] = all_raw
                            if all_errors:
                                out["_errors"] = all_errors
                            print(json.dumps(out, indent=2), flush=True)

                        if mqtt_client:
                            if t_ok:
                                mqtt_client.publish(f"{args.mqtt_topic}/availability", "online", qos=1, retain=True)
                                publish_state(mqtt_client, args, state, cached_attrs)
                            else:
                                mqtt_client.publish(f"{args.mqtt_topic}/availability", "offline", qos=1, retain=True)

                        if args.once:
                            return

                        deadline = time.monotonic() + args.interval
                        while time.monotonic() < deadline and COMMAND_QUEUE.empty():
                            time.sleep(0.1)

            except serial.SerialException as ex:
                print(f"Serieller Fehler ({args.port}): {ex} – erneuter Versuch in 5 s", flush=True)
                if mqtt_client:
                    mqtt_client.publish(f"{args.mqtt_topic}/availability", "offline", qos=1, retain=True)
                if args.once:
                    raise
                time.sleep(5.0)

    except KeyboardInterrupt:
        pass
    finally:
        if mqtt_client:
            mqtt_client.publish(f"{args.mqtt_topic}/availability", "offline", qos=1, retain=True)
            time.sleep(0.2)
            mqtt_client.loop_stop()
            mqtt_client.disconnect()

if __name__ == "__main__":
    main()
